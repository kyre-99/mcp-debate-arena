#!/usr/bin/env python3
"""MCP server that orchestrates multi-CLI debates."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import re


sys.stdout = os.fdopen(sys.stdout.fileno(), "wb", buffering=0)
sys.stdin = os.fdopen(sys.stdin.fileno(), "rb", buffering=0)

SERVER_NAME = os.environ.get("CLI_DEBATE_SERVER_NAME", "cli-debate")
SERVER_VERSION = "0.1.0"
DEFAULT_TIMEOUT_SEC = int(os.environ.get("CLI_DEBATE_TIMEOUT_SEC", "300"))
DEFAULT_MAX_ROUNDS = 5
DEBUG_LOG = Path(
    os.environ.get(
        "CLI_DEBATE_DEBUG_LOG",
        str(Path(tempfile.gettempdir()) / f"{SERVER_NAME}-mcp-debug.log"),
    )
)

_use_ndjson = False


def debug_log(message: str) -> None:
    try:
        DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
        with DEBUG_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def send_response(response: dict[str, Any]) -> None:
    global _use_ndjson

    payload = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if _use_ndjson:
        sys.stdout.write(payload + b"\n")
    else:
        header = f"Content-Length: {len(payload)}\r\n\r\n".encode("utf-8")
        sys.stdout.write(header + payload)
    sys.stdout.flush()


def read_message() -> dict[str, Any] | None:
    global _use_ndjson

    line = sys.stdin.readline()
    if not line:
        return None

    line_text = line.decode("utf-8").rstrip("\r\n")
    if line_text.lower().startswith("content-length:"):
        try:
            content_length = int(line_text.split(":", 1)[1].strip())
        except ValueError:
            return None

        while True:
            header_line = sys.stdin.readline()
            if not header_line:
                return None
            if header_line in {b"\r\n", b"\n"}:
                break

        body = sys.stdin.read(content_length)
        try:
            return json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            return None

    if line_text.startswith("{") or line_text.startswith("["):
        _use_ndjson = True
        try:
            return json.loads(line_text)
        except json.JSONDecodeError:
            return None

    return None


@dataclass
class Participant:
    name: str
    cli: str
    side: str
    model: str | None = None
    extra_args: list[str] | None = None
    persona: str | None = None


class DebateError(Exception):
    pass


def normalize_cli(cli_name: str) -> str:
    value = cli_name.strip().lower()
    aliases = {
        "anthropic": "claude",
        "openai": "codex",
        "google": "gemini",
    }
    return aliases.get(value, value)


def which_or_error(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise DebateError(f"CLI not found in PATH: {binary}")
    return path


def parse_text_from_jsonish(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            text = parse_text_from_jsonish(item)
            if text:
                parts.append(text)
        return "\n".join(parts).strip() or None
    if isinstance(value, dict):
        for key in ("text", "content", "output_text", "result", "message"):
            if key in value:
                text = parse_text_from_jsonish(value[key])
                if text:
                    return text
        return None
    return None


def parse_claude_output(stdout: str) -> str:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    for candidate in reversed(lines):
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        text = parse_text_from_jsonish(payload.get("result"))
        if text:
            return text
    if stdout.strip():
        return stdout.strip()
    raise DebateError("Claude returned empty output")


def parse_gemini_output(stdout: str) -> str:
    if not stdout.strip():
        raise DebateError("Gemini returned empty output")

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout.strip()

    text = (
        parse_text_from_jsonish(payload.get("response"))
        or parse_text_from_jsonish(payload.get("result"))
        or parse_text_from_jsonish(payload)
    )
    if text:
        return text
    raise DebateError("Unable to parse Gemini JSON output")


def parse_codex_output(stdout: str) -> str:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise DebateError("Codex returned empty output")

    final_text: str | None = None
    for line in lines:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue

        if payload.get("type") == "agent_message":
            candidate = parse_text_from_jsonish(payload.get("message"))
            if candidate:
                final_text = candidate
            continue

        if payload.get("type") == "item.completed":
            item = payload.get("item", {})
            if isinstance(item, dict) and item.get("type") == "agent_message":
                candidate = parse_text_from_jsonish(item.get("text"))
                if candidate:
                    final_text = candidate
            continue

        msg = payload.get("msg", {})
        text = parse_text_from_jsonish(msg)
        if text:
            final_text = text

    if final_text:
        return final_text
    return stdout.strip()


def extract_topic(prompt: str) -> str:
    match = re.search(r"Topic:\s*(.+)", prompt)
    return match.group(1).strip() if match else "the topic"


def extract_name(prompt: str) -> str:
    match = re.search(r"Your name:\s*(.+)", prompt)
    return match.group(1).strip() if match else "Mock Speaker"


def extract_side(prompt: str) -> str:
    match = re.search(r"Your side:\s*(.+)", prompt)
    return match.group(1).strip() if match else "unknown"


def extract_persona(prompt: str) -> str:
    match = re.search(r"Persona hint:\s*(.+)", prompt)
    return match.group(1).strip() if match else ""


def run_mock_cli(prompt: str) -> dict[str, Any]:
    topic = extract_topic(prompt)
    name = extract_name(prompt)
    side = extract_side(prompt)
    persona = extract_persona(prompt)
    lower_prompt = prompt.lower()

    if "neutral debate judge" in lower_prompt:
        transcript = prompt.lower()
        affirmative_hits = transcript.count("affirmative") + transcript.count("传统") + transcript.count("责任") + transcript.count("家庭")
        negative_hits = transcript.count("negative") + transcript.count("自主") + transcript.count("选择") + transcript.count("现实")
        winner_side = "affirmative" if affirmative_hits >= negative_hits else "negative"
        winner_name = "Affirmative" if winner_side == "affirmative" else "Negative"
        summary = (
            "Affirmative won by making a more specific and internally consistent case."
            if winner_side == "affirmative"
            else "Negative won by exposing coordination and execution risks more concretely."
        )
        text = json.dumps(
            {
                "winner_side": winner_side,
                "winner_name": winner_name,
                "summary": summary,
                "scores": [
                    {
                        "name": "Affirmative",
                        "side": "affirmative",
                        "logical_strength": 8 if winner_side == "affirmative" else 7,
                        "evidence_quality": 7,
                        "rebuttal_quality": 8 if winner_side == "affirmative" else 7,
                        "consistency": 8,
                    },
                    {
                        "name": "Negative",
                        "side": "negative",
                        "logical_strength": 8 if winner_side == "negative" else 7,
                        "evidence_quality": 7,
                        "rebuttal_quality": 8 if winner_side == "negative" else 7,
                        "consistency": 8,
                    },
                ],
            },
            ensure_ascii=False,
        )
        return {
            "cli": "mock",
            "model": "mock",
            "command": ["mock"],
            "stdout": text,
            "stderr": "",
            "text": text,
        }

    if "opening statement" in lower_prompt:
        if side.lower() == "affirmative":
            text = (
                f"{name} argues on the affirmative side of '{topic}'. "
                f"The core claim is that social continuity, family structure, and intergenerational responsibility still matter in modern society. "
                f"{persona + '. ' if persona else ''}"
                "This side claims that childbirth remains important not only for individual families but also for long-term demographic stability. "
                "It also argues that rejecting older expectations completely may overcorrect and ignore the value many people still place on parenthood."
            )
        else:
            text = (
                f"{name} argues on the negative side of '{topic}'. "
                f"The core claim is that women in modern China should not be bound by historical reproductive expectations. "
                f"{persona + '. ' if persona else ''}"
                "This side emphasizes bodily autonomy, education, career costs, unequal caregiving burdens, and the fact that contemporary family choices are diverse. "
                "It argues that parenthood should be optional rather than treated as a duty inherited from the past."
            )
    else:
        if side.lower() == "affirmative":
            text = (
                f"{name} rebuts that the negative side treats any social expectation as oppression. "
                "The affirmative case is narrower: it argues that childbirth can still be seen as socially valuable and meaningful even in a modern setting. "
                "It also claims that a purely individual-choice framework understates demographic pressure, aging, and the social costs of shrinking family formation."
            )
        else:
            text = (
                f"{name} rebuts that the affirmative side blurs 'valuable' with 'required'. "
                "Even if childbirth has social value, that does not justify expecting women to bear the cost in the same way as before. "
                "The negative side maintains that modern legitimacy comes from consent, equal opportunity, and institutional support rather than inherited gender obligation."
            )

    return {
        "cli": "mock",
        "model": "mock",
        "command": ["mock"],
        "stdout": text,
        "stderr": "",
        "text": text,
    }


def run_cli(cli: str, prompt: str, *, model: str | None, timeout_sec: int, extra_args: list[str] | None) -> dict[str, Any]:
    cli = normalize_cli(cli)
    extra_args = extra_args or []

    if cli == "claude":
        binary = which_or_error("claude")
        cmd = [
            binary,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--permission-mode",
            "plan",
            "--tools",
            "",
            "--no-session-persistence",
        ]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra_args)
    elif cli == "gemini":
        binary = which_or_error("gemini")
        cmd = [
            binary,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--approval-mode",
            "plan",
        ]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra_args)
    elif cli == "codex":
        binary = which_or_error("codex")
        cmd = [
            binary,
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--json",
            "--ephemeral",
        ]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra_args)
        cmd.append(prompt)
    elif cli == "mock":
        return run_mock_cli(prompt)
    else:
        raise DebateError(f"Unsupported CLI: {cli}")
    debug_log(f"RUN {cli}: {' '.join(cmd)}")

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DebateError(f"{cli} timed out after {timeout_sec}s") from exc

    stdout = result.stdout.strip()
    stderr = result.stderr.strip()
    if result.returncode != 0:
        raise DebateError(
            f"{cli} exited with code {result.returncode}. stderr={stderr or '<empty>'}"
        )

    if cli == "claude":
        text = parse_claude_output(stdout)
    elif cli == "gemini":
        text = parse_gemini_output(stdout)
    else:
        text = parse_codex_output(stdout)

    return {
        "cli": cli,
        "model": model,
        "command": cmd,
        "stdout": stdout,
        "stderr": stderr,
        "text": text.strip(),
    }


def format_transcript(rounds: list[dict[str, Any]]) -> str:
    sections: list[str] = []
    for round_info in rounds:
        sections.append(f"Round {round_info['round']}:")
        for speech in round_info["speeches"]:
            sections.append(
                f"{speech['name']} ({speech['side']}, via {speech['cli']}):\n{speech['text']}"
            )
    return "\n\n".join(sections).strip()


def build_opening_prompt(topic: str, participant: Participant, participants: list[Participant], rules: str) -> str:
    opponents = ", ".join(
        f"{item.name}({item.side})" for item in participants if item.name != participant.name
    )
    persona = f"\nPersona hint: {participant.persona}" if participant.persona else ""
    return f"""You are participating in a structured debate.

Topic: {topic}
Your name: {participant.name}
Your side: {participant.side}
Opponents: {opponents}
Rules:
{rules}
{persona}

Task:
1. Give a strong opening statement for your side.
2. Make 2-4 concrete arguments.
3. Anticipate one likely attack from the other side.
4. Keep the response under 350 words.
5. Do not roleplay the other side.
"""


def build_rebuttal_prompt(
    topic: str,
    participant: Participant,
    participants: list[Participant],
    transcript: str,
    round_number: int,
    rules: str,
) -> str:
    opponents = ", ".join(
        f"{item.name}({item.side})" for item in participants if item.name != participant.name
    )
    persona = f"\nPersona hint: {participant.persona}" if participant.persona else ""
    return f"""You are continuing a structured debate.

Topic: {topic}
Your name: {participant.name}
Your side: {participant.side}
Opponents: {opponents}
Current round: {round_number}
Rules:
{rules}
{persona}

Transcript so far:
{transcript}

Task:
1. Write your rebuttal for this round only.
2. Directly attack the weakest point from the other side.
3. Defend your own side against the strongest criticism so far.
4. Add at most one new argument.
5. Keep the response under 280 words.
6. Do not produce a verdict yet.
"""


def build_judge_prompt(topic: str, transcript: str, judging_rule: str) -> str:
    return f"""You are a neutral debate judge.

Topic: {topic}
Judging rule: {judging_rule}

Transcript:
{transcript}

Task:
1. Decide the winner.
2. Give concise scoring by side on logical strength, evidence quality, rebuttal quality, and consistency, each from 1 to 10.
3. Explain the decisive reason in under 180 words.
4. Output valid JSON with this shape only:
{{
  "winner_side": "string",
  "winner_name": "string",
  "summary": "string",
  "scores": [
    {{
      "name": "string",
      "side": "string",
      "logical_strength": 0,
      "evidence_quality": 0,
      "rebuttal_quality": 0,
      "consistency": 0
    }}
  ]
}}
"""


def parse_judgement(text: str, participants: list[Participant]) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned).strip()

    try:
        payload = json.loads(cleaned)
        if isinstance(payload, dict):
            return payload
    except json.JSONDecodeError:
        pass

    names = {item.name.lower(): item for item in participants}
    sides = {item.side.lower(): item.side for item in participants}
    lower_text = text.lower()

    winner_name = next((item.name for key, item in names.items() if key in lower_text), "")
    winner_side = next((value for key, value in sides.items() if key in lower_text), "")
    return {
        "winner_side": winner_side,
        "winner_name": winner_name,
        "summary": cleaned,
        "scores": [],
    }


def build_markdown_report(result: dict[str, Any]) -> str:
    judge = result.get("judge", {})
    parsed = judge.get("parsed", {})
    lines = [
        f"# Debate Report: {result['topic']}",
        "",
        "## Overview",
        "",
        f"- Debate ID: `{result['debate_id']}`",
        f"- Rounds: `{result['max_rounds']}`",
        f"- Judge CLI: `{judge.get('cli', '')}`",
        f"- Winner: `{parsed.get('winner_name', '')}` ({parsed.get('winner_side', '')})",
        "",
        "## Participants",
        "",
    ]

    for participant in result.get("participants", []):
        persona = participant.get("persona") or "None"
        model = participant.get("model") or "default"
        lines.append(
            f"- `{participant['name']}`: side=`{participant['side']}`, cli=`{participant['cli']}`, model=`{model}`, persona={persona}"
        )

    lines.extend(
        [
            "",
            "## Judge Summary",
            "",
            parsed.get("summary", judge.get("raw_text", "")).strip(),
            "",
        ]
    )

    scores = parsed.get("scores", [])
    if scores:
        lines.extend(["## Scores", ""])
        lines.append("| Name | Side | Logic | Evidence | Rebuttal | Consistency |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: |")
        for score in scores:
            lines.append(
                f"| {score.get('name', '')} | {score.get('side', '')} | {score.get('logical_strength', '')} | {score.get('evidence_quality', '')} | {score.get('rebuttal_quality', '')} | {score.get('consistency', '')} |"
            )
        lines.append("")

    lines.extend(["## Transcript", ""])
    for round_info in result.get("rounds", []):
        lines.extend([f"### Round {round_info['round']}", ""])
        for speech in round_info.get("speeches", []):
            lines.extend(
                [
                    f"#### {speech['name']} ({speech['side']}, via {speech['cli']})",
                    "",
                    speech["text"].strip(),
                    "",
                ]
            )

    return "\n".join(lines).strip() + "\n"


def maybe_write_markdown(arguments: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    markdown_path = arguments.get("export_markdown_path")
    markdown = build_markdown_report(result)
    result["markdown"] = markdown

    if markdown_path is not None:
        output_path = Path(str(markdown_path)).expanduser()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(markdown, encoding="utf-8")
        result["markdown_path"] = str(output_path)

    return result


def validate_participants(raw_participants: list[dict[str, Any]]) -> list[Participant]:
    if len(raw_participants) < 2:
        raise DebateError("At least two participants are required")

    participants: list[Participant] = []
    names: set[str] = set()
    for item in raw_participants:
        name = str(item.get("name", "")).strip()
        cli = str(item.get("cli", "")).strip()
        side = str(item.get("side", "")).strip()
        if not name or not cli or not side:
            raise DebateError("Each participant must include name, cli, and side")
        if name in names:
            raise DebateError(f"Duplicate participant name: {name}")
        names.add(name)
        extra_args = item.get("extra_args")
        if extra_args is not None and not isinstance(extra_args, list):
            raise DebateError(f"extra_args for {name} must be a list of strings")
        participants.append(
            Participant(
                name=name,
                cli=normalize_cli(cli),
                side=side,
                model=item.get("model"),
                extra_args=[str(arg) for arg in extra_args] if extra_args else None,
                persona=item.get("persona"),
            )
        )

    distinct_sides = {item.side for item in participants}
    if len(distinct_sides) < 2:
        raise DebateError("Participants must represent at least two different sides")
    return participants


def run_debate(arguments: dict[str, Any]) -> dict[str, Any]:
    topic = str(arguments.get("topic", "")).strip()
    if not topic:
        raise DebateError("topic is required")

    max_rounds = int(arguments.get("max_rounds", 3))
    if max_rounds < 1 or max_rounds > DEFAULT_MAX_ROUNDS:
        raise DebateError("max_rounds must be between 1 and 5")

    timeout_sec = int(arguments.get("timeout_sec", DEFAULT_TIMEOUT_SEC))
    if timeout_sec < 10:
        raise DebateError("timeout_sec must be at least 10")

    raw_participants = arguments.get("participants")
    if not isinstance(raw_participants, list):
        raise DebateError("participants must be a list")
    participants = validate_participants(raw_participants)

    speaking_order_names = arguments.get("speaking_order")
    if speaking_order_names is None:
        speaking_order = participants
    else:
        if not isinstance(speaking_order_names, list):
            raise DebateError("speaking_order must be a list of participant names")
        by_name = {item.name: item for item in participants}
        try:
            speaking_order = [by_name[str(name)] for name in speaking_order_names]
        except KeyError as exc:
            raise DebateError(f"Unknown participant in speaking_order: {exc}") from exc
        if len(speaking_order) != len(participants):
            raise DebateError("speaking_order must include every participant exactly once")

    debate_rules = str(
        arguments.get(
            "rules",
            "Be rigorous, concise, and attack claims rather than people. Avoid repetition.",
        )
    ).strip()
    judging_rule = str(
        arguments.get(
            "judging_rule",
            "Prefer stronger logic, better rebuttals, internal consistency, and specificity over style.",
        )
    ).strip()

    rounds: list[dict[str, Any]] = []
    for round_number in range(1, max_rounds + 1):
        speeches: list[dict[str, Any]] = []
        current_transcript = format_transcript(rounds)
        for participant in speaking_order:
            if round_number == 1:
                prompt = build_opening_prompt(topic, participant, participants, debate_rules)
            else:
                prompt = build_rebuttal_prompt(
                    topic,
                    participant,
                    participants,
                    current_transcript,
                    round_number,
                    debate_rules,
                )

            response = run_cli(
                participant.cli,
                prompt,
                model=participant.model,
                timeout_sec=timeout_sec,
                extra_args=participant.extra_args,
            )
            speech = {
                "round": round_number,
                "name": participant.name,
                "cli": participant.cli,
                "side": participant.side,
                "model": participant.model,
                "text": response["text"],
            }
            speeches.append(speech)
            current_transcript = format_transcript(rounds + [{"round": round_number, "speeches": speeches}])

        rounds.append({"round": round_number, "speeches": speeches})

    transcript = format_transcript(rounds)
    judge_cli = normalize_cli(str(arguments.get("judge_cli", "claude")))
    judge_model = arguments.get("judge_model")
    judge_extra_args = arguments.get("judge_extra_args")
    if judge_extra_args is not None and not isinstance(judge_extra_args, list):
        raise DebateError("judge_extra_args must be a list of strings")

    judge_prompt = build_judge_prompt(topic, transcript, judging_rule)
    judgement_response = run_cli(
        judge_cli,
        judge_prompt,
        model=judge_model,
        timeout_sec=timeout_sec,
        extra_args=[str(arg) for arg in judge_extra_args] if judge_extra_args else None,
    )
    judgement = parse_judgement(judgement_response["text"], participants)

    result = {
        "debate_id": uuid.uuid4().hex,
        "topic": topic,
        "max_rounds": max_rounds,
        "rules": debate_rules,
        "judging_rule": judging_rule,
        "participants": [
            {
                "name": item.name,
                "cli": item.cli,
                "side": item.side,
                "model": item.model,
                "persona": item.persona,
            }
            for item in participants
        ],
        "rounds": rounds,
        "transcript": transcript,
        "judge": {
            "cli": judge_cli,
            "model": judge_model,
            "raw_text": judgement_response["text"],
            "parsed": judgement,
        },
    }
    return maybe_write_markdown(arguments, result)


def tool_text_response(request_id: Any, payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            **({"isError": True} if is_error else {}),
        },
    }


def list_available_clis() -> dict[str, Any]:
    result = []
    for cli in ("claude", "codex", "gemini"):
        path = shutil.which(cli)
        result.append(
            {
                "cli": cli,
                "installed": bool(path),
                "path": path,
            }
        )
    return {"available": result}


def handle_request(request: dict[str, Any]) -> dict[str, Any] | None:
    request_id = request.get("id")
    method = request.get("method", "")
    params = request.get("params", {})

    if request_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}

    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resourceTemplates": []}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "tools": [
                    {
                        "name": "debate",
                        "description": "Run a multi-round debate across local CLIs such as claude, codex, and gemini, then ask a judge CLI to decide the winner.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "topic": {"type": "string", "description": "Debate topic"},
                                "participants": {
                                    "type": "array",
                                    "description": "List of debaters. Each item needs name, cli, and side.",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "name": {"type": "string"},
                                            "cli": {"type": "string"},
                                            "side": {"type": "string"},
                                            "model": {"type": "string"},
                                            "persona": {"type": "string"},
                                            "extra_args": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                            },
                                        },
                                        "required": ["name", "cli", "side"],
                                    },
                                },
                                "max_rounds": {
                                    "type": "integer",
                                    "description": "How many rounds to run, from 1 to 5",
                                },
                                "speaking_order": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "judge_cli": {"type": "string"},
                                "judge_model": {"type": "string"},
                                "judge_extra_args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "rules": {"type": "string"},
                                "judging_rule": {"type": "string"},
                                "timeout_sec": {"type": "integer"},
                                "export_markdown_path": {
                                    "type": "string",
                                    "description": "Optional path to write the debate report as Markdown.",
                                },
                            },
                            "required": ["topic", "participants"],
                        },
                    },
                    {
                        "name": "debate_markdown",
                        "description": "Run the debate and return the same result plus a Markdown report. Optionally writes it to export_markdown_path.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "topic": {"type": "string"},
                                "participants": {
                                    "type": "array",
                                    "items": {"type": "object"},
                                },
                                "max_rounds": {"type": "integer"},
                                "speaking_order": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "judge_cli": {"type": "string"},
                                "judge_model": {"type": "string"},
                                "judge_extra_args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "rules": {"type": "string"},
                                "judging_rule": {"type": "string"},
                                "timeout_sec": {"type": "integer"},
                                "export_markdown_path": {"type": "string"},
                            },
                            "required": ["topic", "participants"],
                        },
                    },
                    {
                        "name": "list_clis",
                        "description": "List whether claude, codex, and gemini are installed in PATH on this machine.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {},
                        },
                    },
                ]
            },
        }

    if method != "tools/call":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"Unknown method: {method}"},
        }

    tool_name = params.get("name", "")
    arguments = params.get("arguments", {})

    try:
        if tool_name == "list_clis":
            return tool_text_response(request_id, list_available_clis())
        if tool_name == "debate":
            return tool_text_response(request_id, run_debate(arguments))
        if tool_name == "debate_markdown":
            return tool_text_response(request_id, run_debate(arguments))
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
        }
    except DebateError as exc:
        debug_log(f"ERROR {exc}")
        return tool_text_response(request_id, {"error": str(exc)}, is_error=True)
    except Exception as exc:
        debug_log(f"UNHANDLED {exc}")
        return tool_text_response(request_id, {"error": f"Unhandled error: {exc}"}, is_error=True)


def main() -> None:
    debug_log(f"Starting {SERVER_NAME} v{SERVER_VERSION}")
    while True:
        request = read_message()
        if request is None:
            break
        response = handle_request(request)
        if response is not None:
            send_response(response)


if __name__ == "__main__":
    main()
