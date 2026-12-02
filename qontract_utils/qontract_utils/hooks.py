import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Self

import stamina
from pydantic import BaseModel, Field

# Type matching stamina.retry() signature exactly
type OnType = (
    type[Exception]
    | tuple[type[Exception], ...]
    | Callable[[Exception], bool | float | timedelta]
)

# Cache for factory signature inspection to avoid per-call overhead.
# Keyed by (factory_id, code_hash) to handle object ID recycling.
_factory_signature_cache: dict[tuple[int, int], list[str]] = {}


def _get_factory_cache_key(factory: Callable[..., Any]) -> tuple[int, int]:
    """Get cache key for factory signature.

    Uses both id() and hash of code object to avoid cache pollution from
    recycled object IDs.
    """
    factory_id = id(factory)
    # Use hash of code object if available (for lambdas/functions)
    try:
        code_hash = hash(factory.__code__)
    except AttributeError:
        # For callables without __code__ (e.g., bound methods), use just id
        code_hash = 0
    return (factory_id, code_hash)


def _inspect_factory_signature(factory: Callable[..., Any]) -> list[str]:
    """Inspect factory signature and return parameter names.

    Args:
        factory: Context factory callable

    Returns:
        List of all parameter names (POSITIONAL_OR_KEYWORD and KEYWORD_ONLY only,
        excluding VAR_POSITIONAL and VAR_KEYWORD).
    """
    cache_key = _get_factory_cache_key(factory)
    if cache_key in _factory_signature_cache:
        return _factory_signature_cache[cache_key]

    sig = inspect.signature(factory)
    param_names = [
        p.name
        for p in sig.parameters.values()
        if p.kind
        in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
    ]

    _factory_signature_cache[cache_key] = param_names
    return param_names


def _validate_factory_signature(
    factory: Callable[..., Any], method: Callable[..., Any]
) -> None:
    """Validate that factory parameters exist in method signature.

    Args:
        factory: Context factory callable
        method: Method being decorated

    Raises:
        TypeError: If factory declares parameter not in method signature
    """
    factory_params = _inspect_factory_signature(factory)
    method_param_names = list(inspect.signature(method).parameters.keys())

    for param_name in factory_params:
        if param_name not in method_param_names:
            msg = (
                f"Context factory parameter '{param_name}' not found in method "
                f"'{method.__name__}' signature. Available parameters: {method_param_names}"
            )
            raise TypeError(msg)


def _build_context_from_args(
    factory: Callable[..., Any],
    instance: Any | None,
    method: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    """Build context by calling factory with extracted method args.

    Args:
        factory: Context factory callable
        instance: Instance for instance methods (None for standalone)
        method: Method being called
        args: Positional arguments passed to method (WITHOUT self)
        kwargs: Keyword arguments passed to method

    Returns:
        Context object created by factory
    """
    factory_params = _inspect_factory_signature(factory)

    if not factory_params:
        return factory()

    # Bind method args (strip self from sig since args don't include it)
    method_sig = inspect.signature(method)
    method_param_list = list(method_sig.parameters.values())
    if method_param_list and method_param_list[0].name == "self":
        method_param_list = method_param_list[1:]
    binding_sig = inspect.Signature(parameters=method_param_list)
    bound_args = binding_sig.bind(*args, **kwargs)
    bound_args.apply_defaults()

    # Build available values: method args + instance as "self"
    available: dict[str, Any] = dict(bound_args.arguments)
    if instance is not None:
        available["self"] = instance

    # Extract what factory needs
    extracted = {name: available[name] for name in factory_params if name in available}
    return factory(**extracted)


@dataclass(frozen=True)
class RetryConfig:
    """Configuration for retry behavior using stamina library.

    All parameters match stamina.retry() signature exactly.
    See: https://stamina.hynek.me/en/stable/api.html

    Args:
        on: Exception type(s) to retry on, or callable for custom backoff logic.
            - Type or tuple: Retry on these exception types
            - Callable: Custom decision function (return False=don't retry, True=retry,
              float/timedelta=retry with custom wait time)
        attempts: Max retry attempts (default: 10)
        timeout: Max total time in seconds (default: 45.0)
        wait_initial: Initial wait in seconds (default: 0.1)
        wait_max: Max wait between retries in seconds (default: 5.0)
        wait_jitter: Jitter in seconds (default: 1.0)
        wait_exp_base: Exponential backoff base (default: 2)

    Examples:
        >>> # Retry network errors up to 5 times with 30s timeout
        >>> config = RetryConfig(on=httpx.HTTPError, attempts=5, timeout=30.0)

        >>> # Custom backoff logic (only retry on 5xx errors)
        >>> def should_retry(exc: Exception) -> bool:
        ...     if isinstance(exc, HTTPError):
        ...         return 500 <= exc.status_code < 600
        ...     return False
        >>> config = RetryConfig(on=should_retry, attempts=5)
    """

    on: OnType
    attempts: int = 10
    timeout: float = 45.0
    wait_initial: float = 0.1
    wait_max: float = 5.0
    wait_jitter: float = 1.0
    wait_exp_base: int = 2


_HTTP_SERVER_ERROR_MIN = 500
# 408 (request timeout) and 429 (rate limited) are client errors but transient.
_RETRYABLE_STATUS_CODES = frozenset({408, 429})


def http_status_code(exc: BaseException) -> int | None:
    """Extract an HTTP status code from an API error, if it carries one.

    Different clients surface HTTP failures differently (httpx/httpx2
    ``HTTPStatusError``, ``clientele`` ``HTTPStatusError``, ``pagerduty``
    ``HttpError``), but they all keep either a ``response`` object with a
    ``status_code`` or a ``status_code`` attribute on the exception itself.

    Args:
        exc: Exception raised by an API client

    Returns:
        The HTTP status code, or None if the error is not HTTP-related
        (connection error, timeout, ...).
    """
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int):
        return status_code

    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code

    return None


def is_retryable_error(exc: BaseException) -> bool:
    """Decide whether an API error can succeed when retried.

    Permanent client errors are never retried: ``401``/``403`` (invalid or
    missing credential) and other ``4xx`` responses cannot start succeeding a
    few seconds later. Retrying them keeps a caller busy for the whole retry
    budget (~45s by default) on an error that is guaranteed to fail, which is
    how a single dead third-party credential turns into an unresponsive
    service instead of one failed request.

    ``408`` and ``429`` are retried because they are explicitly transient, as
    is any error without an HTTP status (connection reset, timeout, ...).

    Args:
        exc: Exception raised by an API client

    Returns:
        True if the call should be retried, False if it should fail fast.

    Examples:
        >>> is_retryable_error(ConnectionError())
        True
    """
    status_code = http_status_code(exc)
    if status_code is None:
        return True

    return (
        status_code >= _HTTP_SERVER_ERROR_MIN or status_code in _RETRYABLE_STATUS_CODES
    )


# Public constant for clients to explicitly disable retry
NO_RETRY_CONFIG = RetryConfig(on=Exception, attempts=1)
# Do not retry errors that cannot succeed - see is_retryable_error()
DEFAULT_RETRY_CONFIG = RetryConfig(on=is_retryable_error)


class Hooks(BaseModel, frozen=True):
    """Hook configuration for API clients.

    Supports multiple usage patterns:

    1. **Decorator on Instance Methods** (recommended for API client methods):
       Use @invoke_with_hooks(context_factory) on instance methods.
       Hooks retrieved from self._hooks.

    2. **Decorator on Standalone Functions/Static Methods**:
       Use @invoke_with_hooks(context_factory, hooks=Hooks(...)).
       Hooks passed directly in decorator.

    3. **Direct Invocation** (for one-off calls):
       Use hooks.invoke() or hooks.with_context().invoke().

    Examples:
        Instance method pattern (API clients):
        >>> class MyApi:
        ...     def __init__(self, hooks: Hooks | None = None):
        ...         _hooks = hooks or Hooks()
        ...         self._hooks = Hooks(
        ...             pre_hooks=[_metrics_hook, *_hooks.pre_hooks],
        ...             post_hooks=_hooks.post_hooks,
        ...             error_hooks=_hooks.error_hooks,
        ...             retry_hooks=_hooks.retry_hooks,
        ...             retry_config=_hooks.retry_config,
        ...         )
        ...
        ...     @invoke_with_hooks(lambda self: MyContext(method="test"))
        ...     def test(self) -> str:
        ...         return "result"

        Standalone function pattern:
        >>> @invoke_with_hooks(
        ...     context_factory=lambda: {"operation": "transform"},
        ...     hooks=Hooks(pre_hooks=[logging_hook], retry_config=NO_RETRY_CONFIG)
        ... )
        ... def transform_data(data: dict) -> dict:
        ...     return process(data)

        Static method pattern:
        >>> class Validator:
        ...     @staticmethod
        ...     @invoke_with_hooks(
        ...         context_factory=lambda: {"operation": "validate"},
        ...         hooks=Hooks(pre_hooks=[metrics_hook])
        ...     )
        ...     def validate(data: dict) -> bool:
        ...         return schema.validate(data)

        Direct invocation without context:
        >>> def my_function(x: int) -> int:
        ...     return x * 2
        >>> hooks = Hooks(pre_hooks=[logging_hook], retry_config=NO_RETRY_CONFIG)
        >>> result = hooks.invoke(my_function, 5)
        >>> # Pre-hooks run with empty dict context, then my_function(5) executes

        Direct invocation with context:
        >>> @dataclass(frozen=True)
        ... class RequestContext:
        ...     method: str
        ...     endpoint: str
        >>> def make_request(url: str) -> dict:
        ...     return {"status": 200}
        >>> hooks = Hooks(pre_hooks=[rate_limit_hook], retry_config=NO_RETRY_CONFIG)
        >>> context = RequestContext(method="GET", endpoint="/users")
        >>> result = hooks.with_context(context).invoke(make_request, "https://api.example.com/users")
        >>> # Pre-hooks run with RequestContext, then make_request() executes
    """

    pre_hooks: list[Callable[..., None]] = Field(default_factory=list)
    post_hooks: list[Callable[..., None]] = Field(default_factory=list)
    # Called as hook(*hook_args, exc) - i.e. (exception,) with no context, or
    # (context, exception) with one - so a hook can inspect/convert the
    # exception that triggered it.
    error_hooks: list[Callable[..., None]] = Field(default_factory=list)
    # Called as hook(*hook_args, attempt_num) - same trailing-arg convention.
    retry_hooks: list[Callable[..., None]] = Field(default_factory=list)
    retry_config: RetryConfig | None = None

    def with_context(self, context: Any) -> Self:
        """Set context for hook execution.

        Args:
            context: Context object to pass to hooks. Can be any type (dict, dataclass, etc.)

        Returns:
            Self for method chaining with invoke()

        Examples:
            >>> context = {"method": "GET", "url": "/users"}
            >>> hooks.with_context(context).invoke(fetch_users)
        """
        self._context = context
        return self

    def invoke(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Invoke a function with hook execution.

        Executes pre-hooks, the function, post-hooks, and handles errors with error-hooks.
        If with_context() was called, hooks receive that context; otherwise empty dict.

        Args:
            func: Function to execute
            *args: Positional arguments for func
            **kwargs: Keyword arguments for func

        Returns:
            Return value from func

        Examples:
            Without context:
            >>> hooks = Hooks(pre_hooks=[log_hook])
            >>> result = hooks.invoke(my_function, "arg1", kwarg="value")

            With context:
            >>> ctx = {"method": "POST", "endpoint": "/users"}
            >>> result = hooks.with_context(ctx).invoke(create_user, user_data)
        """
        context = getattr(self, "_context", None)
        wrapper = _ExecutionWrapper(hooks=self)
        return InvokeWithHooksMethod(func, lambda: context).__get__(wrapper)(
            *args, **kwargs
        )


def with_hooks(*, hooks: Hooks | None = None) -> Callable[[type], type]:
    """Class decorator to automatically merge built-in hooks with user hooks.

    The decorator intercepts the ``hooks`` parameter in ``__init__``, merges
    built-in hooks (from decorator) with user hooks (from ``__init__``
    parameter), and sets ``self._hooks``.

    Args:
        hooks: Built-in hooks configuration (metrics, logging, latency).
            Defaults to ``Hooks()`` if not provided.

    Examples:
        With built-in hooks (recommended for API clients)::

            @with_hooks(hooks=Hooks(
                pre_hooks=[_metrics_hook, _latency_hook],
                post_hooks=[_end_hook],
            ))
            class MyApi:
                def __init__(self, ..., hooks: Hooks | None = None):
                    # self._hooks automatically set (merged hooks)
                    pass

        Without built-in hooks (just user hooks passthrough)::

            @with_hooks()
            class SimpleApi:
                def __init__(self, ..., hooks: Hooks | None = None):
                    # self._hooks = user hooks or Hooks()
                    pass
    """
    decorator_hooks = hooks or Hooks()

    def decorator(cls: type) -> type:
        original_init = cls.__init__  # type: ignore[misc]

        @functools.wraps(original_init)
        def wrapped_init(self: Any, *args: Any, **kwargs: Any) -> None:
            # Extract hooks parameter using inspect
            sig = inspect.signature(original_init)
            bound_args = sig.bind(self, *args, **kwargs)
            bound_args.apply_defaults()

            # Get hooks parameter (or None)
            if "hooks" not in bound_args.arguments:
                msg = (
                    f"Class {cls.__name__} must have a 'hooks' parameter in __init__ "
                    "to use @with_hooks decorator"
                )
                raise ValueError(msg)

            user_hooks = bound_args.arguments["hooks"] or Hooks()

            # Merge hooks: decorator hooks BEFORE user hooks
            merged_hooks = Hooks(
                pre_hooks=[*decorator_hooks.pre_hooks, *user_hooks.pre_hooks],
                post_hooks=[*decorator_hooks.post_hooks, *user_hooks.post_hooks],
                error_hooks=[*decorator_hooks.error_hooks, *user_hooks.error_hooks],
                retry_hooks=[*decorator_hooks.retry_hooks, *user_hooks.retry_hooks],
                retry_config=user_hooks.retry_config or decorator_hooks.retry_config,
            )

            # Set _hooks on instance
            self._hooks = merged_hooks

            # Remove hooks parameter from call to original __init__
            del bound_args.arguments["hooks"]

            # Call original __init__ without hooks parameter
            original_init(self, *bound_args.args[1:], **bound_args.kwargs)

        cls.__init__ = wrapped_init  # type: ignore[misc]
        return cls

    return decorator


class _ExecutionWrapper:
    """Internal wrapper class to bind InvokeWithHooksMethod descriptor."""

    def __init__(self, hooks: Hooks | None = None) -> None:
        self._hooks = hooks or Hooks()


class invoke_with_hooks:  # ruff: ignore[invalid-class-name] - lowercase for decorator API aesthetics
    """Method decorator for API calls with hook and retry support.

    Args:
        context_factory: Callable that creates context object from method arguments.
                        Signature: (instance, *args, **kwargs) -> Context
        retry_config: Optional retry configuration to override instance._retry_config.
                     Use NO_RETRY_CONFIG to disable retries for this specific method.

    Examples:
        >>> class MyApi:
        ...     def __init__(self, ..., hooks: Hooks | None = None):
        ...         self._hooks = hooks

        ...     @invoke_with_hooks(
        ...         lambda self: MyApiCallContext(
        ...             method="users.list",
        ...             verb="GET",
        ...             workspace=self.workspace_name
        ...         )
        ...     )
        ...     def users_list(self):
        ...         return self._client.user_list()
        ...
        ...     # Disable retry for specific method
        ...     @invoke_with_hooks(
        ...         lambda self: MyApiCallContext(method="test", verb="GET"),
        ...         retry_config=NO_RETRY_CONFIG
        ...     )
        ...     def test_connection(self) -> bool:
        ...         return self._sc.test_connection()
    """

    def __init__(
        self,
        context_factory: Callable[..., Any] | None = None,
        retry_config: RetryConfig | None = None,
        hooks: Hooks | None = None,
    ) -> None:
        self.context_factory = context_factory
        if retry_config is not None and hooks is not None:
            raise ValueError("Cannot specify both retry_config and hooks in decorator")
        self.retry_config = retry_config
        self.hooks = hooks

    def __call__[**P, R](self, func: Callable[P, R]) -> Callable[P, R]:
        """Wrap function with InvokeWithHooksMethod descriptor."""
        # Validate factory signature against method signature at decoration time
        if self.context_factory is not None:
            _validate_factory_signature(self.context_factory, func)
        return InvokeWithHooksMethod(
            func, self.context_factory, self.retry_config, self.hooks
        )


class InvokeWithHooksMethod:
    """Descriptor that wraps methods with hooks and retry support.

    Retrieves hook configuration from the instance (_retry_config, _pre_hooks, etc.)
    and executes the method with stamina.retry_context.
    """

    def __init__(
        self,
        func: Callable[..., Any],
        context_factory: Callable[..., Any] | None = None,
        retry_config: RetryConfig | None = None,
        hooks: Hooks | None = None,
    ) -> None:
        self.func = func
        self.context_factory = context_factory
        if retry_config is not None and hooks is not None:
            raise ValueError("Cannot specify both retry_config and hooks")
        self.retry_config = retry_config
        self.hooks = hooks
        # Copy metadata from the wrapped function
        self.__name__ = func.__name__
        self.__doc__ = func.__doc__
        self.__module__ = func.__module__
        self.__qualname__ = func.__qualname__
        self.__annotations__ = func.__annotations__

    def _create_wrapper(
        self,
        hooks: Hooks,
        instance: Any | None,
        callable_name: str,
        prepend_args: tuple[Any, ...] = (),
    ) -> Callable[..., Any]:
        """Create wrapper function with hooks and retry support."""
        if inspect.isgeneratorfunction(self.func):
            effective_retry = self.retry_config or hooks.retry_config
            if effective_retry is not None and effective_retry is not NO_RETRY_CONFIG:
                msg = (
                    f"Retry is not supported for generator method "
                    f"{callable_name!r}. Remove retry_config or refactor the "
                    "method to return a materialized result."
                )
                raise ValueError(msg)
            return self._create_generator_wrapper(hooks, instance, prepend_args)
        return self._create_sync_wrapper(hooks, instance, callable_name, prepend_args)

    def _create_generator_wrapper(
        self,
        hooks: Hooks,
        instance: Any | None,
        prepend_args: tuple[Any, ...] = (),
    ) -> Callable[..., Any]:
        """Create wrapper for generator functions.

        Uses yield from so pre/post/error hooks fire around actual iteration,
        not around generator object creation. No retry support — stamina's
        retry_context cannot wrap yield boundaries.
        """

        @functools.wraps(self.func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if self.context_factory is not None:
                context = _build_context_from_args(
                    self.context_factory, instance, self.func, args, kwargs
                )
            else:
                context = None

            hook_args = (context,) if context is not None else ()

            for hook in hooks.pre_hooks:
                hook(*hook_args)

            try:
                yield from self.func(*prepend_args, *args, **kwargs)
            except Exception as exc:
                for hook in hooks.error_hooks:
                    hook(*hook_args, exc)
                raise
            finally:
                for hook in hooks.post_hooks:
                    hook(*hook_args)

        return wrapper

    def _create_sync_wrapper(
        self,
        hooks: Hooks,
        instance: Any | None,
        callable_name: str,
        prepend_args: tuple[Any, ...] = (),
    ) -> Callable[..., Any]:
        """Create wrapper for regular (non-generator) functions."""

        @functools.wraps(self.func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            # Build context from args at call time
            if self.context_factory is not None:
                context = _build_context_from_args(
                    self.context_factory, instance, self.func, args, kwargs
                )
            else:
                context = None

            hook_args = (context,) if context is not None else ()
            retry_config = self.retry_config or hooks.retry_config or NO_RETRY_CONFIG

            # Pre-hooks (once before retry)
            for hook in hooks.pre_hooks:
                hook(*hook_args)

            try:
                # Retry loop with proper callable identification
                retry_ctx = stamina.retry_context(
                    on=retry_config.on,
                    attempts=retry_config.attempts,
                    timeout=retry_config.timeout,
                    wait_initial=retry_config.wait_initial,
                    wait_max=retry_config.wait_max,
                    wait_jitter=retry_config.wait_jitter,
                    wait_exp_base=retry_config.wait_exp_base,
                )

                for attempt in retry_ctx.with_name(callable_name, (), {}):
                    with attempt:
                        # Retry hooks (not on first attempt)
                        if attempt.num > 1:
                            for retry_hook in hooks.retry_hooks:
                                retry_hook(*hook_args, attempt.num)

                        # Execute method - no yield, just return!
                        return self.func(*prepend_args, *args, **kwargs)
            except Exception as exc:
                for hook in hooks.error_hooks:
                    hook(*hook_args, exc)
                raise
            finally:
                # Post hooks
                for hook in hooks.post_hooks:
                    hook(*hook_args)

        return wrapper

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Direct call - for standalone functions and static methods."""
        if self.hooks is None:
            raise ValueError(
                "Cannot call decorated function directly without hooks parameter. "
                "Use @invoke_with_hooks(hooks=Hooks(...)) or call as instance method."
            )

        callable_name = self.func.__name__

        # Create and execute wrapper (instance=None for standalone)
        wrapper = self._create_wrapper(
            hooks=self.hooks,
            instance=None,
            callable_name=callable_name,
            prepend_args=(),
        )
        return wrapper(*args, **kwargs)

    def __get__(self, instance: Any | None, _owner: type | None = None) -> Any:
        """Descriptor protocol - binds method to instance.

        Args:
            instance: Instance of a class with _hooks attribute, or None when accessed on the class itself.
        """
        if instance is None:
            return self

        # Get hook config from instance (or use override from decorator)
        # If decorator has explicit hooks, use those; otherwise use instance._hooks
        hooks: Hooks = self.hooks or instance._hooks  # ruff: ignore[private-member-access]

        prepend_args: tuple[Any, ...] = ()

        # Determine callable name and prepend args
        if isinstance(instance, _ExecutionWrapper):
            # executed via Hooks.invoke()
            callable_name = self.func.__name__
            # For Hooks.invoke(), the instance is the wrapper, not the actual instance
            context_instance = None
        else:
            callable_name = f"{instance.__class__.__name__}.{self.func.__name__}"
            # add instance (self) as first argument for class instance method calls
            prepend_args = (instance,)
            context_instance = instance

        # Create and return wrapper
        return self._create_wrapper(
            hooks=hooks,
            instance=context_instance,
            callable_name=callable_name,
            prepend_args=prepend_args,
        )
