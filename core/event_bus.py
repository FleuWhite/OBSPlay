from collections import defaultdict
from typing import Callable, Any


class EventBus:
    """Simple synchronous event bus for inter-module communication."""

    def __init__(self):
        self._handlers: dict[str, list[Callable]] = defaultdict(list)

    def subscribe(self, event: str, handler: Callable) -> None:
        self._handlers[event].append(handler)

    def unsubscribe(self, event: str, handler: Callable) -> None:
        try:
            self._handlers[event].remove(handler)
        except ValueError:
            pass

    def emit(self, event: str, **kwargs: Any) -> None:
        handlers = list(self._handlers[event])
        for handler in handlers:
            try:
                handler(**kwargs)
            except Exception as e:
                print(f"[EventBus] Error in handler for '{event}': {e}")
