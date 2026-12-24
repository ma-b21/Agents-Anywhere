"""Codex tool input uses a server request, never an approval decision."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from connector.runtime_protocol import (
    InputRequestForm,
    InputRequestOption,
    InputRequestQuestion,
    RuntimeInvalidRequestError,
    SessionNotice,
)

INPUT_METHOD = "item/tool/requestUserInput"
INPUT_CLOSED = "codex/userInputClosed"
INPUT_PREFIX = "codex_input_"
NOTICE_PREFIX = "notice_" + INPUT_PREFIX


def required_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing Codex question field")
    return value


@dataclass(frozen=True, slots=True)
class CodexInput:
    form: InputRequestForm
    native_ids: tuple[str, ...]

    @classmethod
    def parse(cls, params: Mapping[str, Any]) -> CodexInput:
        raw = params.get("questions")
        if not isinstance(raw, list) or not raw:
            raise ValueError("Missing Codex questions")
        questions: list[InputRequestQuestion] = []
        ids: list[str] = []
        for index, row in enumerate(raw):
            if not isinstance(row, Mapping) or row.get("isSecret", False) is not False:
                # v1 inputRequest has no protected secret field. Never turn a secret
                # request into a plain text entry or persist its prompt.
                raise ValueError("Unsupported Codex question")
            native_id = required_text(row.get("id"))
            if native_id in ids:
                raise ValueError("Duplicate Codex question")
            ids.append(native_id)
            options = []
            values = row.get("options")
            if values is None:
                values = []
            if not isinstance(values, list):
                raise TypeError("Invalid Codex options")
            for i, option in enumerate(values):
                if not isinstance(option, Mapping):
                    raise TypeError("Invalid Codex option")
                description = option.get("description")
                options.append(
                    InputRequestOption(
                        option_id=f"o_{i}",
                        label=required_text(option.get("label")),
                        description=description
                        if isinstance(description, str)
                        else None,
                    )
                )
            header = row.get("header")
            questions.append(
                InputRequestQuestion(
                    question_id=f"q_{index}",
                    prompt=required_text(row.get("question")),
                    header=header if isinstance(header, str) else None,
                    options=tuple(options),
                    allow_custom=not options or row.get("isOther", True) is True,
                )
            )
        return cls(InputRequestForm(tuple(questions)), tuple(ids))

    def notice(
        self, session_id: str, params: Mapping[str, Any], request_id: str
    ) -> SessionNotice:
        return SessionNotice(
            notice_id=f"notice_{request_id}",
            session_id=session_id,
            runtime="codex",
            type="interaction",
            title="Codex needs your input",
            interaction_type="input_request",
            blocking={"scope": "session", "targetId": session_id},
            response_required=True,
            actions=(
                self.form.action(),
                {"actionId": "cancel", "label": "Cancel", "style": "secondary"},
            ),
            source={
                "component": "codex.tool.request_user_input",
                "threadId": params["threadId"],
                "itemId": params["itemId"],
            },
            context={
                "requestId": request_id,
                "turnId": params["turnId"],
                "inputStatus": "pending",
                "requestKind": "questionnaire",
            },
            metadata={"source": INPUT_METHOD},
        )

    def response(self, action_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        if action_id == "cancel":
            if "answers" in data:
                raise RuntimeInvalidRequestError("Unexpected answers for cancel")
            return {"answers": {}}
        if action_id != "submit":
            raise RuntimeInvalidRequestError("Unknown Codex question action")
        try:
            parsed = self.form.parse_answers(data)
        except ValueError as exc:
            raise RuntimeInvalidRequestError("Check the selected answers") from exc
        answers = {}
        for native_id, question in zip(
            self.native_ids, self.form.questions, strict=True
        ):
            selected = parsed[question.question_id]
            labels = {o.option_id: o.label for o in question.options}
            answer = selected.custom_text or labels[selected.option_ids[0]]
            answers[native_id] = {"answers": [answer]}
        return {"answers": answers}
