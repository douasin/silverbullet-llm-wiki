"""Claude Code PreToolUse hook: a tool call that falls under a self-check rule is refused until the
answers to that rule's questions are in the call's answers file, and then goes through when the
identical call is sent again. A call that went through and was then stopped by something else goes
through when it is sent again; once it has run, the identical call is asked again.

An Edit that changes nothing but numbers in one line goes through unasked when an Edit of that kind
to the same line went through with answers no longer ago than
SECONDS_AN_EDIT_OF_NUMBERS_IN_AN_ANSWERED_LINE_GOES_UNASKED.

usage (stdin is the hook's JSON):
  PreToolUse
    python self_check_gate.py write       every call the hook is attached to falls under the rule
    python self_check_gate.py long-task   only a call that carries a sign of waiting or running long does
  PostToolUse and PostToolUseFailure, for the tools of both rules
    python self_check_gate.py after-call  the call has run

A call is identified by its tool name and its whole input. Under ~/.claude/self_check/<session id>/:
  <fingerprint>.refused               empty; the call was refused and has not gone through since
  <fingerprint>.md                    the answers the caller writes, one line per question
  <fingerprint>.passed                empty; the call went through and has not run yet
  answered/<time>_<fingerprint>.md    the answers of every call that went through
  <fingerprint of a line>.line        empty; last changed when an Edit of numbers in that line went
                                      through with answers

Another hook brings a rule of its own by calling find_refusal_of_call_and_keep_its_records. The
call's records under that rule are named <fingerprint><an ending the hook gives> where the list
above has <fingerprint>, and after-call takes their .passed away as well.
"""
import hashlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

RECORDS = Path.home() / ".claude" / "self_check"
ANSWERED_DIRECTORY_NAME = "answered"
MINIMUM_ANSWER_CHARACTERS = 10
MAXIMUM_ANSWER_CHARACTERS = 120
FINGERPRINT_CHARACTERS = 16
TOOL_NAME_OF_EDIT = "Edit"
# A whole number or a decimal that is not part of a name or of a longer run of digits and dots.
NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
SECONDS_AN_EDIT_OF_NUMBERS_IN_AN_ANSWERED_LINE_GOES_UNASKED = 600

QUESTION_ABOUT_EQUIVALENT_IMPLEMENTATION = "是否已有等價實作？"
QUESTION_ABOUT_LOG_OR_PROBE = "這次寫入是不是自己要加 log、探針、計數？有程式就直接讀程式，不加。不可以為了辯護手上的 log 放棄直接讀程式。"
WRITE_QUESTIONS = (
    "是否會因這次修改失去寫作權？",
    "是否已理清修改的影響？",
    QUESTION_ABOUT_EQUIVALENT_IMPLEMENTATION,
    "這次寫入指得回使用者原句的哪個詞？",
    "所有和改動有關的上下關係都得讀原文，不能只讀 index。讀完之後：有沒有重覆設計？代碼架構是否合理？有沒有確認完所有的 post actions？",
    "做一件事最好的方式永遠只有一個。這次寫的是那唯一且正確的一個嗎？「改得少」「最小」「省事」不是它正確的理由。知道有更好的做法而沒用它，答案就是「不是」，這筆不該寫。",
    QUESTION_ABOUT_LOG_OR_PROBE,
)
LONG_TASK_QUESTIONS = (
    "先查 memory：這個 sleep／等待有沒有照 memory 的 no-silent-long-waits？",
    "長時間任務有沒有斷點檢查：它前期就失敗的話，在什麼時候、看什麼會發現？",
    "跑這個是要知道什麼？讀程式就能知道的，直接讀，不跑它來驗證猜測。",
)
TOOLS_THAT_ALWAYS_RUN_LONG = ("Agent", "Workflow", "ScheduleWakeup")
LONG_TIMEOUT_MILLISECONDS = 60_000
WAIT_WORDING = re.compile(r"\bsleep\b|\btimeout\s+/t\b", re.IGNORECASE)

ANSWER_OPENING_WHEN_NOTHING_EQUIVALENT_EXISTS = "沒有"
ANSWER_OPENING_WHEN_AN_EQUIVALENT_EXISTS = "有"
ANSWER_OPENING_WHEN_CALL_USES_THE_EQUIVALENT = re.compile(r"有[，,]\s*這筆用它")
NAME_IN_BACKTICKS = re.compile(r"`([^`]+)`")
ANSWER_OPENING_WHEN_WRITE_ADDS_NO_LOG_OR_PROBE_OF_ITS_OWN = "不是"

# Where Claude Code keeps the transcript of a session: <project>/<session id>.jsonl
PROJECTS = Path.home() / ".claude" / "projects"
WORDS_QUOTED_IN_ANSWER = re.compile(r"「([^」]+)」")
KIND_OF_ORIGIN_OF_WHAT_THE_USER_TYPED = "human"


def compose_refusal(opening: str, call_noun: str, answer_that_stops: str, answers_path: Path,
                    questions, answer_requirements) -> str:
    return (f"擋下：{opening}\n"
            f"逐題查過，用 Write 把每一題查到的事實（哪個檔、哪一句、結果）填進答案檔，一題一行，行首寫題號（例：1. ……）。"
            f"只寫事實，不寫理由，不替做法辯護；每題 {MINIMUM_ANSWER_CHARACTERS} 到 {MAXIMUM_ANSWER_CHARACTERS} 個字，檔裡不放別的行。"
            f"答案檔存好就夠了，回覆裡不必重複。存好後把同一個{call_noun}原樣再送一次才會放行。\n"
            f"答案檔：{answers_path}\n"
            f"有任何一題答不出來，或答案是{answer_that_stops}：不要重送，只回報卡住的那一題與原因。\n"
            + "\n".join(f"{number}. {question}" for number, question in enumerate(questions, start=1))
            + "\n"
            + "".join(f"第 {number} 題的答案{wording}\n"
                      for number, (wording, _) in sorted(answer_requirements.items())))


def find_sign_of_waiting_or_running_long(event) -> str:
    """The sign that marks the call as a wait or a long task, or "" when it carries none."""
    tool_input = event["tool_input"]
    if event["tool_name"] in TOOLS_THAT_ALWAYS_RUN_LONG:
        return f"工具是 {event['tool_name']}"
    if tool_input.get("run_in_background"):
        return "run_in_background 是 true"
    if tool_input.get("timeout", 0) > LONG_TIMEOUT_MILLISECONDS:
        return f"timeout 設成 {tool_input['timeout']} 毫秒"
    wait_wording = WAIT_WORDING.search(tool_input["command"])
    if wait_wording:
        return f"指令裡有「{wait_wording.group(0)}」"
    return ""


def is_write_to_answers_file_of_refused_call(event) -> bool:
    file_path = event["tool_input"].get("file_path")
    if not file_path:
        return False
    answers_path = Path(file_path).resolve()
    return (answers_path.parent == (RECORDS / event["session_id"]).resolve()
            and answers_path.suffix == ".md"
            and answers_path.with_suffix(".refused").exists())


def find_problem_in_answer_about_equivalent_implementation(answer: str, text_of_call: str) -> str:
    """What keeps the answer from being accepted, worded to follow the question's number; "" when
    nothing does. Accepted: nothing equivalent exists, or the call uses the equivalent, whose name
    the answer gives in backticks and the call's input contains."""
    if answer.startswith(ANSWER_OPENING_WHEN_NOTHING_EQUIVALENT_EXISTS):
        return ""
    if not answer.startswith(ANSWER_OPENING_WHEN_AN_EQUIVALENT_EXISTS):
        return "要以「沒有」或「有，這筆用它」開頭"
    if not ANSWER_OPENING_WHEN_CALL_USES_THE_EQUIVALENT.match(answer):
        return "答了已有等價實作：用它，不另寫一份，這筆不該寫；這筆就是在用它時才以「有，這筆用它」開頭"
    names = NAME_IN_BACKTICKS.findall(answer)
    if not names:
        return "答「有，這筆用它」時要用反引號寫出那個既有實作的名稱"
    if not any(name in text_of_call for name in names):
        return "用反引號寫的名稱沒有出現在這筆寫入的路徑或內容裡"
    return ""


def find_problem_in_answer_about_log_or_probe(answer: str, text_of_call: str) -> str:
    """What keeps the answer from being accepted, worded to follow the question's number; "" when
    nothing does. Accepted: the caller is not adding a log, probe or count of its own. No reason
    given for adding one is accepted."""
    if answer.startswith(ANSWER_OPENING_WHEN_WRITE_ADDS_NO_LOG_OR_PROBE_OF_ITS_OWN):
        return ""
    return "要以「不是」開頭。自己要加 log、探針、計數的，什麼理由都不收：這筆不該寫，直接讀程式"


def list_texts_the_user_typed_in_transcript_entry(entry) -> list:
    """The texts the user typed that the entry of a transcript holds: a message of the user, or
    one the user sent while a turn was running. Empty for any other entry, among them the summary
    that replaces an earlier part of the conversation, the notification of a task, a message of
    another agent and the result of a tool."""
    if (entry.get("type") == "user" and not entry.get("isSidechain")
            and not entry.get("isCompactSummary") and not entry.get("isMeta")):
        holder_of_origin, content = entry, entry["message"]["content"]
    elif entry.get("type") == "attachment" and entry["attachment"].get("type") == "queued_command":
        holder_of_origin, content = entry["attachment"], entry["attachment"]["prompt"]
    else:
        return []
    if holder_of_origin.get("origin", {}).get("kind") != KIND_OF_ORIGIN_OF_WHAT_THE_USER_TYPED:
        return []
    if isinstance(content, str):
        return [content]
    return [part["text"] for part in content if part.get("type") == "text"]


def is_text_in_message_the_user_typed_in_session(text: str, session_id: str) -> bool:
    """Whether the text stands in a message the user typed in the session."""
    text_as_written_in_transcript = json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8")
    for transcript_path in PROJECTS.glob(f"*/{session_id}.jsonl"):
        with open(transcript_path, "rb") as transcript:
            for line in transcript:
                if text_as_written_in_transcript not in line:
                    continue
                texts_the_user_typed = list_texts_the_user_typed_in_transcript_entry(json.loads(line))
                if any(text in text_typed for text_typed in texts_the_user_typed):
                    return True
    return False


def find_problem_in_answer_that_quotes_the_user(answer: str, session_id: str) -> str:
    """What keeps the answer from being accepted, worded to follow the question's number; "" when
    nothing does. Accepted: the answer quotes words in 「」, and every piece it quotes stands in a
    message the user typed in the session."""
    pieces_quoted = WORDS_QUOTED_IN_ANSWER.findall(answer)
    if not pieces_quoted:
        return "要用「」引使用者的原話"
    for piece in pieces_quoted:
        if not is_text_in_message_the_user_typed_in_session(piece, session_id):
            return f"引的「{piece}」沒有一字不差出現在這個 session 裡使用者打的訊息中"
    return ""


WRITE_ANSWER_REQUIREMENTS = {
    WRITE_QUESTIONS.index(QUESTION_ABOUT_EQUIVALENT_IMPLEMENTATION) + 1: (
        "只收兩種開頭：「沒有」（後面寫查了哪些檔）；「有，這筆用它」（後面用反引號寫出那個既有實作的名稱，"
        "這個名稱要出現在這筆寫入的路徑或內容裡）。已有等價實作而這筆不是用它：這筆不該寫。",
        find_problem_in_answer_about_equivalent_implementation),
    WRITE_QUESTIONS.index(QUESTION_ABOUT_LOG_OR_PROBE) + 1: (
        "只收「不是」開頭：這筆不是加 log、探針、計數；或是使用者下令加的（後面用「」引他下令的那句原話）。"
        "自己要加的，「執行時才有」「讀程式得不到」這些理由都不收：這筆不該寫，直接讀程式；"
        "讀完仍然不知道的，回報使用者要知道什麼。",
        find_problem_in_answer_about_log_or_probe),
}


def find_marker_of_line_in_which_edit_changes_only_numbers(event):
    """The marker file of the one line in which the call, an Edit, changes numbers and nothing
    else, or None for any other call. A line is told by its file, its line number and its text
    with the numbers left out."""
    tool_input = event["tool_input"]
    if event["tool_name"] != TOOL_NAME_OF_EDIT or tool_input.get("replace_all"):
        return None
    old_text, new_text = tool_input["old_string"], tool_input["new_string"]
    file_path = Path(tool_input["file_path"])
    if "\n" in old_text + new_text or not file_path.is_file():
        return None
    text = file_path.read_text(encoding="utf-8", errors="replace")
    if text.count(old_text) != 1:
        return None
    start_of_line = text.rfind("\n", 0, text.index(old_text)) + 1
    line = text[start_of_line:].split("\n", 1)[0]
    line_without_numbers = NUMBER.sub("\n", line)
    if NUMBER.sub("\n", line.replace(old_text, new_text)) != line_without_numbers:
        return None
    line_number = text.count("\n", 0, start_of_line) + 1
    line_fingerprint = compute_fingerprint([str(file_path.resolve()), line_number, line_without_numbers])
    return RECORDS / event["session_id"] / f"{line_fingerprint}.line"


def is_edit_of_numbers_in_line_answered_lately(event) -> bool:
    """Whether the call is an Edit that changes only numbers in one line, and an Edit of that kind
    to the same line went through with answers no longer ago than the seconds set above."""
    marker_of_line = find_marker_of_line_in_which_edit_changes_only_numbers(event)
    if not marker_of_line or not marker_of_line.exists():
        return False
    seconds_since_answers = time.time() - marker_of_line.stat().st_mtime
    return seconds_since_answers <= SECONDS_AN_EDIT_OF_NUMBERS_IN_AN_ANSWERED_LINE_GOES_UNASKED


def describe_write_rule(event):
    """(opening, call noun, answer that stops, questions, answer requirements) for a write, or None
    for a write of answers and for an edit of numbers in a line answered lately. Answer
    requirements: question number -> (wording shown under the questions, function that finds the
    problem in that question's answer)."""
    if (is_write_to_answers_file_of_refused_call(event)
            or is_edit_of_numbers_in_line_answered_lately(event)):
        return None
    return "寫入前先自檢。", "寫入", "不該寫", WRITE_QUESTIONS, WRITE_ANSWER_REQUIREMENTS


def describe_long_task_rule(event):
    """(opening, call noun, answer that stops, questions, answer requirements) for a call that
    carries a sign of waiting or running long, or None for any other call."""
    sign = find_sign_of_waiting_or_running_long(event)
    if not sign:
        return None
    return (f"這個呼叫會等待或長時間執行（{sign}），送出前先自檢。", "呼叫", "不該送",
            LONG_TASK_QUESTIONS, {})


DESCRIBE_RULE_BY_NAME = {"write": describe_write_rule, "long-task": describe_long_task_rule}
USAGE_AFTER_THE_CALL_HAS_RUN = "after-call"


def compute_fingerprint(identity) -> str:
    text = json.dumps(identity, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:FINGERPRINT_CHARACTERS]


def compute_call_fingerprint(event) -> str:
    return compute_fingerprint([event["tool_name"], event["tool_input"]])


def find_problems_in_answers(answers_path: Path, question_count: int, answered_directory: Path,
                             answer_requirements, text_of_call: str) -> list:
    """What keeps the answers file from being accepted, one entry per problem; empty when nothing does."""
    if not answers_path.exists():
        return ["答案檔還沒有寫"]
    answers = answers_path.read_text(encoding="utf-8")
    problems = []
    for number in range(1, question_count + 1):
        answer = re.search(rf"^\s*{number}[.．、]\s*(.*)$", answers, re.MULTILINE)
        if not answer or len(answer.group(1).strip()) < MINIMUM_ANSWER_CHARACTERS:
            problems.append(f"第 {number} 題沒有答案，或答案不到 {MINIMUM_ANSWER_CHARACTERS} 個字")
        elif len(answer.group(1).strip()) > MAXIMUM_ANSWER_CHARACTERS:
            problems.append(f"第 {number} 題超過 {MAXIMUM_ANSWER_CHARACTERS} 個字，只寫查到的事實與結果，不寫理由")
        elif number in answer_requirements:
            problem = answer_requirements[number][1](answer.group(1).strip(), text_of_call)
            if problem:
                problems.append(f"第 {number} 題{problem}")
    if len([line for line in answers.splitlines() if line.strip()]) > question_count:
        problems.append("答案檔裡有題目以外的行，只能一題一行")
    if any(earlier.read_text(encoding="utf-8") == answers for earlier in answered_directory.glob("*.md")):
        problems.append("和這個 session 先前交過的一份答案一字不差")
    return problems


def find_refusal_of_call_and_keep_its_records(event, rule, ending_of_records_name: str) -> str:
    """The text that refuses the call until the answers to the rule's questions are accepted, or
    "" when the call goes through. The call's records under the rule are kept under the call's
    fingerprint followed by the ending, which tells them from its records under another rule."""
    session_directory = RECORDS / event["session_id"]
    records_name = compute_call_fingerprint(event) + ending_of_records_name
    passed_marker = session_directory / f"{records_name}.passed"
    if passed_marker.exists():
        return ""
    opening, call_noun, answer_that_stops, questions, answer_requirements = rule
    refused_marker = session_directory / f"{records_name}.refused"
    answers_path = session_directory / f"{records_name}.md"
    answered_directory = session_directory / ANSWERED_DIRECTORY_NAME
    if refused_marker.exists():
        text_of_call = "\n".join(value for value in event["tool_input"].values() if isinstance(value, str))
        problems = find_problems_in_answers(answers_path, len(questions), answered_directory,
                                            answer_requirements, text_of_call)
        if not problems:
            answered_directory.mkdir(exist_ok=True)
            answers_path.replace(answered_directory / f"{datetime.now():%Y%m%d_%H%M%S_%f}_{records_name}.md")
            refused_marker.replace(passed_marker)
            marker_of_line = find_marker_of_line_in_which_edit_changes_only_numbers(event)
            if marker_of_line:
                marker_of_line.touch()
            return ""
        opening = "答案檔還不能放行：" + "；".join(problems) + "。"
    session_directory.mkdir(parents=True, exist_ok=True)
    refused_marker.touch()
    return compose_refusal(opening, call_noun, answer_that_stops, answers_path, questions,
                           answer_requirements)


def main():
    sys.stderr.reconfigure(encoding="utf-8")
    event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if sys.argv[1] == USAGE_AFTER_THE_CALL_HAS_RUN:
        passed_markers_of_call = (RECORDS / event["session_id"]).glob(
            f"{compute_call_fingerprint(event)}*.passed")
        for passed_marker in passed_markers_of_call:
            passed_marker.unlink()
        return
    rule = DESCRIBE_RULE_BY_NAME[sys.argv[1]](event)
    if not rule:
        return
    refusal = find_refusal_of_call_and_keep_its_records(event, rule, "")
    if refusal:
        sys.stderr.write(refusal)
        sys.exit(2)


if __name__ == "__main__":
    main()
