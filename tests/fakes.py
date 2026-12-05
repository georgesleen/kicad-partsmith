"""Test doubles for the partsmith seams."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from partsmith.errors import BackNavigation
from partsmith.selectors import SelectionOption


@dataclass
class Question:
    """One question a ScriptedPrompter received: its kind, text, and default."""

    kind: str
    prompt: str
    default: object


@dataclass
class ScriptedPrompter:
    """Prompter that answers from a script and records every question.

    Each answer is a string. A select answer is an option value, and ``None`` takes the
    default. A text or yes/no answer of ``""`` also takes the default.
    """

    answers: list[str | None]
    questions: list[Question] = field(default_factory=list)

    def _next(self, question: Question) -> str | None:
        self.questions.append(question)
        if not self.answers:
            raise AssertionError(f"unscripted question: {question}")
        return self.answers.pop(0)

    def text(self, prompt: str) -> str:
        return self._next(Question("text", prompt, None)) or ""

    def yes_no(self, prompt: str, default: bool) -> bool:
        answer = self._next(Question("yes_no", prompt, default))
        return default if not answer else answer.lower().startswith("y")

    def select(
        self,
        *,
        title: str,
        options: Sequence[SelectionOption],
        default_value: str | None = None,
        preview: Callable[[SelectionOption], Sequence[str]] | None = None,
        detail: Callable[[SelectionOption], Sequence[str]] | None = None,
        image_preview: Callable[[SelectionOption], Path | None] | None = None,
        allow_back: bool = False,
    ) -> SelectionOption:
        answer = self._next(Question("select", title, default_value))
        if answer == "__back__":
            if not allow_back:
                raise AssertionError(f"__back__ used on prompt without allow_back: {title!r}")
            raise BackNavigation()
        value = default_value if answer is None else answer
        for option in options:
            if option.value == value:
                return option
        raise AssertionError(f"{value!r} is not an option of {title!r}")
