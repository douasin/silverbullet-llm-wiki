"""Claude Code PreToolUse hook for the Bash and PowerShell tools: a call that deletes is refused,
unless the whole call is the one accepted form and every target of it passes the checks below.
A call that runs a script file whose text deletes, or that runs text that is not in the command,
is refused as well. A call refused for one of these reasons stays refused however often it is
sent again.

usage (stdin is the hook's JSON):
  python deletion_gate.py

The one accepted form, where the whole command is nothing but:
  Bash         rm [-r] [-f] TARGET...
  PowerShell   Remove-Item [-Recurse] [-Force] -LiteralPath TARGET[,TARGET...]
A target is accepted when all of these hold:
  - it is written as an absolute path with a drive letter, without a variable, a command
    substitution, a wildcard, ~ or ..
  - it exists
  - neither it, nor a directory above it, nor anything inside it is a junction, a symlink or
    named .git

An accepted deletion goes through unasked when every target lies below the working directory of
the session or below the temporary directory. With a target that lies elsewhere it is refused
until the answers to the questions about the deletion are accepted, and then goes through when
the identical call is sent again. The questions are asked the way self_check_gate.py asks its
own, and that file keeps the answers: it has to stand beside this one, and its after-call hook
has to be attached to both tools, or a call that has run is not asked again.
"""
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path, PureWindowsPath

from self_check_gate import (find_problem_in_answer_that_quotes_the_user,
                             find_refusal_of_call_and_keep_its_records)

TOOL_NAME_OF_BASH = "Bash"
TOOL_NAME_OF_POWERSHELL = "PowerShell"
SECONDS_ALLOWED_FOR_LOOKING_INSIDE_TARGETS = 8
LONGEST_WORD_TRIED_AS_FILE_PATH = 260
CHARACTERS_AROUND_WORDING = " \t\r\n;&|({\"'`"

COMMAND_START = (r"(?:^|[;&|({\n\"'`]|/c\s|\b(?:then|do|else|sudo|xargs|exec|execdir|call|start)\s)"
                 r"\s*")
GIT_UP_TO_SUBCOMMAND = (r"\bgit(?:\.exe)?"
                        r"(?:\s+(?:-c\s+(?:\"[^\"]*\"|'[^']*'|\S+)|-{1,2}[\w-]+(?:=\S+)?))*\s+")
GIT_TARGET_THAT_IS_A_WHOLE_DIRECTORY = r"(?:\./?|:/|\*)(?=[\s;&|)]|$)"
# docker rm takes a container away and nothing on the host, so it does not count as a deletion.
# A docker command that takes volumes away does. The words of a docker command may stand in one
# string or in a list, so quotes and commas may come between them.
BETWEEN_WORDS_OF_DOCKER_COMMAND = r"[\s\"',]+"
DOCKER_UP_TO_SUBCOMMAND = r"\bdocker(?:\.exe)?" + BETWEEN_WORDS_OF_DOCKER_COMMAND
DOCKER_FLAG_FOR_VOLUMES = r"(?:(?<![\w-])-(?!-)[a-z]*v[a-z]*(?![\w-])|--volumes\b)"
DOCKER_CONTAINER_REMOVAL = re.compile(
    DOCKER_UP_TO_SUBCOMMAND + r"(?:container" + BETWEEN_WORDS_OF_DOCKER_COMMAND + r")?rm\b",
    re.IGNORECASE)
DOCKER_COMMAND_THAT_TAKES_VOLUMES_AWAY = re.compile("|".join((
    DOCKER_CONTAINER_REMOVAL.pattern + r"[^;&|\n]*?" + DOCKER_FLAG_FOR_VOLUMES,
    (r"\bdocker(?:\.exe)?[\s\"',-]+compose\b[^;&|\n]*?\bdown\b[^;&|\n]*?"
     + DOCKER_FLAG_FOR_VOLUMES),
    (DOCKER_UP_TO_SUBCOMMAND + r"system" + BETWEEN_WORDS_OF_DOCKER_COMMAND
     + r"prune\b[^;&|\n]*?--volumes\b"),
    DOCKER_UP_TO_SUBCOMMAND + r"volume" + BETWEEN_WORDS_OF_DOCKER_COMMAND + r"prune\b",
)), re.IGNORECASE)
DELETION_WORDING_ANYWHERE = re.compile("|".join((
    r"(?<![\w-])rm(?:_r?f?|dir|tree)?(?:sync)?(?![\w-])",
    r"(?<![\w-])unlink(?:sync|at)?(?![\w-])",
    r"(?<![\w-])(?:shred|rimraf|removedirs|send2trash)(?![\w-])",
    r"\bos\.remove\b|(?<![\w.])remove\s*\(|\bremove_(?:dir|entry|entry_secure|file)\b",
    r"\bfs\w*\.remove\w*|\bemptydir(?:sync)?\b",
    r"\bdelete\w*\s*\(",
    r"\bremove-\w+|\bclear-(?:recyclebin|disk)\b|\bformat-volume\b",
    r"(?<![\w-])-delete\b|--delete\b[\w-]*|--remove-source-files\b|--remove-files\b",
    r"(?:-X|--request)[\s=]*[\"']?delete\b|-method\s+[\"']?delete\b",
    r"\brobocopy\b[^;&|\n]*/(?:mir|purge|mov|move)\b",
    GIT_UP_TO_SUBCOMMAND + (r"(?:clean\b|reset\b[^;&|\n]*\s--hard\b|stash\s+(?:drop|clear)\b"
                            r"|worktree\s+remove\b"
                            r"|restore\b(?![^;&|\n]*--staged)[^;&|\n]*[ \t]"
                            + GIT_TARGET_THAT_IS_A_WHOLE_DIRECTORY
                            + r"|restore\b(?=[^;&|\n]*(?:--worktree\b|\s-w\b))[^;&|\n]*[ \t]"
                            + GIT_TARGET_THAT_IS_A_WHOLE_DIRECTORY
                            + r"|checkout\s+(?:" + GIT_TARGET_THAT_IS_A_WHOLE_DIRECTORY
                            + r"|(?:\S+\s+)?--[ \t]+(?:[^\s;&|]+[ \t]+)*"
                            + GIT_TARGET_THAT_IS_A_WHOLE_DIRECTORY + r"))"),
    r"\bdiskpart\b|\bmkfs\b[.\w]*|\bdd\b[^;&|\n]*\bof=",
)), re.IGNORECASE)
DELETION_COMMAND_AT_COMMAND_START = re.compile(
    COMMAND_START + r"(?:(?:rd|del|erase|ri)(?:\.exe)?(?=\s|$)|format(?:\.com)?\s+[a-z]:)",
    re.IGNORECASE)

PYTHON_INTERPRETER_NAME = r"python[\d.]*w?|py"
INTERPRETER_NAME = (r"(?:bash|sh|zsh|dash|ksh|" + PYTHON_INTERPRETER_NAME
                    + r"|node|nodejs|deno|bun|pwsh|powershell|cmd|ruby|perl|php)")
RUN_OF_TEXT_THAT_IS_NOT_IN_THE_COMMAND = re.compile("|".join((
    (r"(?<!\|)\|\s*(?:sudo\s+)?" + INTERPRETER_NAME
     + r"(?:\.exe)?(?:\s+-(?:s\b[^;&|\n]*)?)?\s*(?=$|[;&|)\n])"),
    r"\|\s*(?:iex|invoke-expression)\b",
    COMMAND_START + r"(?:eval|iex|invoke-expression)(?=\s|$)",
    r"\b(?:pwsh|powershell)(?:\.exe)?\b[^;|\n]*?\s-e(?:c|n[a-z]*)?\s",
    r"\b(?:bash|sh|zsh|source)\s+<\(|(?:^|[;&|\n])\s*\.\s+<\(",
)), re.IGNORECASE)
RUN_OF_TEXT_THAT_IS_NOT_IN_THE_COMMAND_BY_TOOL_NAME = {
    TOOL_NAME_OF_BASH: re.compile(r"(?:^|[;&|\n])\s*\"?(?:\$\(|`|\$\{?\w+\}?\"?(?=\s|$))"),
    TOOL_NAME_OF_POWERSHELL: re.compile(r"(?:^|[;|{(\n])\s*&\s*[$(]"),
}

SCRIPT_FILE_SUFFIXES = (".py", ".pyw", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd",
                        ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".php")
SUFFIXES_OF_SCRIPTS_MADE_OF_COMMANDS = (".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd", "")
# Script files a call may name whatever their text says: the ones that are copied to the NAS
# and run there, and the ones the user has named one by one. Set the folder below to where this
# repository is cloned.
FOLDER_OF_FILES_COPIED_TO_THE_NAS = Path.home() / "silverbullet-llm-wiki"
SCRIPT_FILES_WHOSE_TEXT_IS_NOT_LOOKED_INTO = (
    FOLDER_OF_FILES_COPIED_TO_THE_NAS / "bridge" / "server.py",
    FOLDER_OF_FILES_COPIED_TO_THE_NAS / "bridge" / "funnel_watchdog.sh",
    FOLDER_OF_FILES_COPIED_TO_THE_NAS / "bridge" / "funnel_watchdog_hourly.sh",
    FOLDER_OF_FILES_COPIED_TO_THE_NAS / "audio" / "server.py",
)
# A word of a command that begins like this names a file on the NAS, not one on this machine.
START_OF_PATHS_ON_THE_NAS = "/volume1/"
NAME_OF_COMMAND_THAT_RUNS_SCRIPT_FILES = re.compile(
    INTERPRETER_NAME
    + r"|source|\.|tsx|ts-node|uv|uvx|poetry|pipenv|conda|npx|pytest|env|sudo|time|nohup|winpty"
      r"|call|start|command|exec",
    re.IGNORECASE)
# python -m MODULE with one of these modules reads the files it is given and runs none of them.
PYTHON_MODULES_THAT_RUN_NONE_OF_THE_FILES_THEY_ARE_GIVEN = ("py_compile",)
PYTHON_OPTION_THAT_TAKES_NO_VALUE = re.compile(r"-[bBdEiIOPqsSuvx]+")

TARGET_WORD = r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',]+)"
TARGET_WORD_PARTS = re.compile(r"\"([^\"\n]*)\"|'([^'\n]*)'|([^\s\"',]+)")
ACCEPTED_FORM_BY_TOOL_NAME = {
    TOOL_NAME_OF_BASH: re.compile(
        rf"\s*rm(?:[ \t]+-[rRf]+)*(?:[ \t]+--)?((?:[ \t]+{TARGET_WORD})+)\s*"),
    TOOL_NAME_OF_POWERSHELL: re.compile(
        rf"\s*Remove-Item(?:[ \t]+-(?:Recurse|Force))*[ \t]+-LiteralPath[ \t]+"
        rf"({TARGET_WORD}(?:[ \t]*,[ \t]*{TARGET_WORD})*)(?:[ \t]+-(?:Recurse|Force))*\s*",
        re.IGNORECASE),
}
CHARACTER_NOT_ACCEPTED_IN_QUOTED_TARGET = re.compile(r"[^\w ./\\:+=@()-]")
CHARACTER_NOT_ACCEPTED_IN_UNQUOTED_TARGET = re.compile(r"[^\w./\\:+=@-]")

# What an accepted deletion is asked when a target of it lies below neither the working directory
# nor the temporary directory.
ENDING_OF_RECORDS_NAME_OF_DELETION = "-deletion"
QUESTION_ABOUT_WORDS_OF_THE_USER = "使用者哪一句話叫你刪這個目標？用「」引他的原話。"
QUESTIONS_ABOUT_DELETION = (
    QUESTION_ABOUT_WORDS_OF_THE_USER,
    "這個目標是誰建的？這個 session 建的就寫哪一筆呼叫建的；不是就寫「不是這個 session 建的」。",
    "目標裡面有什麼？單檔寫檔名與大小；資料夾寫檔案數，以及是哪一筆呼叫列出來的。",
    "刪掉之後救得回來嗎？寫備份或版控在哪；都沒有就寫「沒有備份也沒有版控，救不回來」。",
)


def find_deletion_wording(text: str, command_names_count: bool) -> str:
    """The first piece of the text that reads as a deletion, or "" when no piece does. Names that
    are a deletion only where a command starts are looked for when command_names_count is set.
    A docker command that takes volumes away reads as one; the words of a docker command that
    takes a container away are left out of the text before the rest is looked at."""
    wording = DOCKER_COMMAND_THAT_TAKES_VOLUMES_AWAY.search(text)
    if not wording:
        text = DOCKER_CONTAINER_REMOVAL.sub(lambda removal: " " * len(removal.group(0)), text)
        wording = DELETION_WORDING_ANYWHERE.search(text)
    if not wording and command_names_count:
        wording = DELETION_COMMAND_AT_COMMAND_START.search(text)
    if not wording:
        return ""
    return wording.group(0).strip(CHARACTERS_AROUND_WORDING)


def find_run_of_text_that_is_not_in_the_command(command: str, tool_name: str) -> str:
    """The first piece of the command that runs text the command itself does not hold (piped into
    an interpreter, encoded, evaluated, or taken from a variable or another command's output),
    or "" when no piece does."""
    wording = (RUN_OF_TEXT_THAT_IS_NOT_IN_THE_COMMAND.search(command)
               or RUN_OF_TEXT_THAT_IS_NOT_IN_THE_COMMAND_BY_TOOL_NAME[tool_name].search(command))
    if not wording:
        return ""
    return wording.group(0).strip(CHARACTERS_AROUND_WORDING)


def split_command_into_words_of_each_simple_command(command: str) -> list:
    """One list of words for each simple command in the command. A pair of quotes holds one word
    together and is dropped; no character is read as an escape."""
    simple_commands, words, characters_of_word, open_quote, word_started = [], [], [], "", False
    for character in command:
        if open_quote:
            if character == open_quote:
                open_quote = ""
            else:
                characters_of_word.append(character)
            continue
        if character in "\"'":
            open_quote, word_started = character, True
            continue
        if character not in " \t\r\n;|&(){}<>":
            characters_of_word.append(character)
            word_started = True
            continue
        if word_started:
            words.append("".join(characters_of_word))
            characters_of_word, word_started = [], False
        if character in "\n;|&(){}" and words:
            simple_commands.append(words)
            words = []
    if word_started:
        words.append("".join(characters_of_word))
    if words:
        simple_commands.append(words)
    return simple_commands


def resolve_word_as_file_path(word: str, working_directory: Path) -> Path:
    text = word.split("::")[0]
    if word.startswith("-") and "=" in word:
        text = text.split("=", 1)[1]
    path_with_drive_as_directory = re.fullmatch(r"/([A-Za-z])/(.*)", text)
    if path_with_drive_as_directory:
        text = f"{path_with_drive_as_directory.group(1)}:/{path_with_drive_as_directory.group(2)}"
    elif text.startswith(("~/", "~\\")):
        text = str(Path.home()) + text[1:]
    return working_directory / text


def is_run_of_python_module_that_runs_none_of_the_files_it_is_given(command_name: str,
                                                                    words: list) -> bool:
    """Whether the words of the simple command are python, then options that take no value, then
    -m, then one of the modules that run none of the files they are given."""
    if not re.fullmatch(PYTHON_INTERPRETER_NAME, command_name):
        return False
    words_after_options = words[1:]
    while (words_after_options
           and PYTHON_OPTION_THAT_TAKES_NO_VALUE.fullmatch(words_after_options[0])):
        words_after_options = words_after_options[1:]
    option_and_module = words_after_options[:2]
    return (len(option_and_module) == 2 and option_and_module[0] == "-m"
            and option_and_module[1] in PYTHON_MODULES_THAT_RUN_NONE_OF_THE_FILES_THEY_ARE_GIVEN)


def list_script_files_the_command_runs_and_words_naming_missing_ones(command: str,
                                                                    working_directory: Path):
    """(the script files the command runs that exist, the words of the command that name a script
    file to run that does not exist)."""
    script_files, words_naming_missing_script_files = [], []
    for words in split_command_into_words_of_each_simple_command(command):
        while words and re.fullmatch(r"\w+=.*", words[0]):
            words = words[1:]
        if not words:
            continue
        command_name = (PureWindowsPath(words[0]).name or words[0]).lower().removesuffix(".exe")
        if is_run_of_python_module_that_runs_none_of_the_files_it_is_given(command_name, words):
            continue
        runs_script_files = NAME_OF_COMMAND_THAT_RUNS_SCRIPT_FILES.fullmatch(command_name)
        words_with_script_suffix = [word for word in words
                                    if word.split("::")[0].lower().endswith(SCRIPT_FILE_SUFFIXES)]
        if not runs_script_files and words[0] not in words_with_script_suffix:
            continue
        candidates = list(words_with_script_suffix)
        if runs_script_files:
            candidates += [word for word in words[1:] if not word.startswith("-")][:1]
        for word in dict.fromkeys(candidates):
            if (len(word) > LONGEST_WORD_TRIED_AS_FILE_PATH or "\n" in word
                    or word.startswith(START_OF_PATHS_ON_THE_NAS)):
                continue
            path = resolve_word_as_file_path(word, working_directory)
            if path.is_file():
                script_files.append(path)
            elif word in words_with_script_suffix:
                words_naming_missing_script_files.append(word)
    return script_files, words_naming_missing_script_files


def find_line_with_deletion_wording_in_script_file(script_file: Path) -> str:
    """"line N: the line" for the first line of the script file that reads as a deletion, or ""
    when no line does."""
    command_names_count = script_file.suffix.lower() in SUFFIXES_OF_SCRIPTS_MADE_OF_COMMANDS
    lines = script_file.read_text(encoding="utf-8", errors="replace").splitlines()
    for number, line in enumerate(lines, start=1):
        if find_deletion_wording(line, command_names_count):
            return f"第 {number} 行：{line.strip()[:120]}"
    return ""


def convert_target_to_windows_path_text(target: str, tool_name: str) -> str:
    """The target as X:\\... text, or "" when it is not written as an absolute path with a drive
    letter."""
    if tool_name == TOOL_NAME_OF_BASH:
        drive_as_directory = re.fullmatch(r"/([A-Za-z])(/.*)?", target)
        if drive_as_directory:
            rest = (drive_as_directory.group(2) or "/")[1:]
            return f"{drive_as_directory.group(1).upper()}:\\" + rest.replace("/", "\\")
    if re.match(r"[A-Za-z]:[\\/]", target):
        return target.replace("/", "\\")
    return ""


def find_link_or_git_directory_inside(directory: str, deadline: float) -> str:
    """Why the inside of the directory is not accepted, or "" when it is."""
    directories_to_look_in = [directory]
    while directories_to_look_in:
        if time.monotonic() > deadline:
            return f"裡面的東西太多，{SECONDS_ALLOWED_FOR_LOOKING_INSIDE_TARGETS} 秒內看不完"
        with os.scandir(directories_to_look_in.pop()) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    return f"裡面有 junction 或 symlink（{entry.path}）"
                if entry.name.lower() == ".git":
                    return f"裡面有 .git（{entry.path}）"
                if entry.is_dir(follow_symlinks=False):
                    directories_to_look_in.append(entry.path)
    return ""


def list_targets_of_deletion_in_accepted_form(command: str, tool_name: str) -> list:
    """(target, whether it stands in quotes) for each target of the command, or an empty list when
    the whole command is not one deletion in the accepted form."""
    accepted_form = ACCEPTED_FORM_BY_TOOL_NAME[tool_name].fullmatch(command)
    if not accepted_form:
        return []
    return [(in_double_quotes or in_single_quotes or unquoted, not unquoted)
            for in_double_quotes, in_single_quotes, unquoted
            in TARGET_WORD_PARTS.findall(accepted_form.group(1))]


def find_reason_target_is_not_accepted(target: str, quoted: bool, tool_name: str,
                                       deadline: float) -> str:
    """Why the target is not accepted, or "" when it is."""
    character_not_accepted = (CHARACTER_NOT_ACCEPTED_IN_QUOTED_TARGET if quoted
                              else CHARACTER_NOT_ACCEPTED_IN_UNQUOTED_TARGET).search(target)
    if character_not_accepted:
        return f"含有不接受的字元「{character_not_accepted.group(0)}」"
    if tool_name == TOOL_NAME_OF_BASH and "\\" in target:
        return "Bash 工具裡的路徑分隔要寫 /，不寫 \\"
    windows_path_text = convert_target_to_windows_path_text(target, tool_name)
    if not windows_path_text:
        return "不是帶磁碟代號的絕對路徑（要寫成 C:/… 這種）"
    text_below_drive = windows_path_text[3:]
    if not text_below_drive:
        return "是磁碟的最上層"
    for name in text_below_drive.removesuffix("\\").split("\\"):
        if name in ("", ".", "..") or ":" in name or name != name.strip(" ") or name.endswith("."):
            return f"路徑裡有不接受的一段「{name}」"
    if not os.path.lexists(windows_path_text):
        return "不存在"
    actual_path_text = os.path.realpath(windows_path_text)
    if os.path.normcase(actual_path_text) != os.path.normcase(str(Path(windows_path_text))):
        return f"經過 junction、symlink 或短檔名，實際位置是 {actual_path_text}"
    if ".git" in (part.lower() for part in Path(actual_path_text).parts):
        return "是 .git 或在 .git 裡面"
    if os.path.isdir(actual_path_text):
        return find_link_or_git_directory_inside(actual_path_text, deadline)
    return ""


def find_reason_deletion_is_not_accepted(command: str, tool_name: str, deadline: float) -> str:
    """Why the command is not an accepted deletion, or "" when it is one."""
    targets = list_targets_of_deletion_in_accepted_form(command, tool_name)
    if not targets:
        return "整個呼叫不是只有一個照上面寫法寫的刪除指令"
    for target, quoted in targets:
        reason = find_reason_target_is_not_accepted(target, quoted, tool_name, deadline)
        if reason:
            return f"目標 {target} {reason}"
    return ""


def compose_refusal_of_deletion(wording: str, reason: str) -> str:
    return (f"擋下：這個呼叫裡有刪除（{wording}）。這種呼叫不會放行，原樣重送也一樣。\n"
            "刪除只接受下面這一種寫法，整個呼叫只有這一個指令，不串其它指令：\n"
            "  Bash 工具：rm -rf \"C:/…/要刪的目標\"\n"
            "  PowerShell 工具：Remove-Item -Recurse -Force -LiteralPath 'C:\\…\\要刪的目標'\n"
            "目標要全部符合：\n"
            "  - 寫成帶磁碟代號的絕對路徑，不含變數、指令代入、萬用字元、~、..\n"
            "  - 現在存在\n"
            "  - 目標本身、它上層的目錄、它裡面，都沒有 junction、symlink、.git\n"
            f"這個呼叫沒有被接受的原因：{reason}\n"
            "接下來：\n"
            "  - 要刪的東西符合上面的條件：改成上面的寫法再送。\n"
            "  - 不符合條件：不要換別的指令或寫成腳本去刪；把要刪什麼、為什麼回報給使用者，由使用者自己刪。\n"
            "  - 這個呼叫不是要刪除，只是文字裡有這些字：改用不含這些字的做法（搜尋檔案內容用 Grep 工具）。\n")


def find_refusal_of_call(event) -> str:
    """The text that refuses the call for what it deletes or runs, or "" when nothing of that
    refuses it."""
    command = event["tool_input"]["command"]
    tool_name = event["tool_name"]
    working_directory = Path(event["cwd"])
    deadline = time.monotonic() + SECONDS_ALLOWED_FOR_LOOKING_INSIDE_TARGETS
    wording = find_deletion_wording(command, True)
    if wording:
        reason = find_reason_deletion_is_not_accepted(command, tool_name, deadline)
        if not reason:
            return ""
        return compose_refusal_of_deletion(wording, reason)
    run_of_text = find_run_of_text_that_is_not_in_the_command(command, tool_name)
    if run_of_text:
        return (f"擋下：這個呼叫執行的內容不在指令文字裡（{run_of_text}），檢查不了它會不會刪除。"
                "這種呼叫不會放行，原樣重送也一樣。\n"
                "把要執行的指令直接寫在呼叫裡，或把內容存成腳本檔再執行那個腳本檔。\n")
    script_files, words_naming_missing_script_files = (
        list_script_files_the_command_runs_and_words_naming_missing_ones(command, working_directory))
    if words_naming_missing_script_files:
        return (f"擋下：這個呼叫要執行腳本檔 {words_naming_missing_script_files[0]}，"
                f"但從工作目錄 {working_directory} 找不到它，檢查不了它的內容。\n"
                "把腳本檔的路徑寫成絕對路徑再送。\n")
    for script_file in script_files:
        if script_file.resolve() in SCRIPT_FILES_WHOSE_TEXT_IS_NOT_LOOKED_INTO:
            continue
        line = find_line_with_deletion_wording_in_script_file(script_file)
        if line:
            return (f"擋下：這個呼叫執行的腳本檔裡有刪除（{script_file} {line}）。"
                    "含刪除的腳本檔不會放行，原樣重送也一樣。\n"
                    "不要改寫腳本或換別的指令去執行；把要執行什麼、為什麼回報給使用者，由使用者自己執行。\n")
    return ""


def list_directories_below_which_a_target_is_deleted_unasked(working_directory: Path) -> list:
    """The working directory and the temporary directory, each left out when it is the home
    directory, a directory above the home directory, or the top of a drive."""
    home = Path.home().resolve()
    directories = []
    for directory in (working_directory.resolve(), Path(tempfile.gettempdir()).resolve()):
        if directory == home or directory in home.parents or directory == Path(directory.anchor):
            continue
        directories.append(directory)
    return directories


def describe_rule_for_deletion_of_targets(event, targets: list):
    """(opening, call noun, answer that stops, questions, answer requirements) for the deletion of
    the targets, in the form find_refusal_of_call_and_keep_its_records takes a rule in."""
    session_id = event["session_id"]
    answer_requirements = {
        QUESTIONS_ABOUT_DELETION.index(QUESTION_ABOUT_WORDS_OF_THE_USER) + 1: (
            "要用「」引原話，「」裡的每一段都要一字不差出現在這個 session 裡使用者打的訊息中。"
            "使用者沒有叫你刪這個目標：這個呼叫不該送。",
            lambda answer, text_of_call: find_problem_in_answer_that_quotes_the_user(answer, session_id)),
    }
    return (f"這個呼叫要刪的目標不在工作目錄或暫存目錄底下（{'、'.join(targets)}），刪除前先答題。",
            "呼叫", "不該刪", QUESTIONS_ABOUT_DELETION, answer_requirements)


def find_refusal_of_accepted_deletion_and_keep_its_records(event) -> str:
    """For a call that is a deletion in the accepted form with a target below neither the working
    directory nor the temporary directory: the text that refuses it until the answers to the
    questions about the deletion are accepted, with its records kept; "" once they are accepted.
    "" for any other call."""
    command = event["tool_input"]["command"]
    tool_name = event["tool_name"]
    directories = list_directories_below_which_a_target_is_deleted_unasked(Path(event["cwd"]))
    targets_asked_about = []
    for target, _ in list_targets_of_deletion_in_accepted_form(command, tool_name):
        actual_path = Path(os.path.realpath(convert_target_to_windows_path_text(target, tool_name)))
        if not any(directory in actual_path.parents for directory in directories):
            targets_asked_about.append(target)
    if not targets_asked_about:
        return ""
    return find_refusal_of_call_and_keep_its_records(
        event, describe_rule_for_deletion_of_targets(event, targets_asked_about),
        ENDING_OF_RECORDS_NAME_OF_DELETION)


def main():
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        refusal = (find_refusal_of_call(event)
                   or find_refusal_of_accepted_deletion_and_keep_its_records(event))
    except Exception as error:
        refusal = (f"擋下：刪除檢查執行時出錯（{type(error).__name__}: {error}），"
                   "這個呼叫沒有被檢查，所以不放行。把這段訊息回報給使用者。\n")
    if refusal:
        sys.stderr.write(refusal)
        sys.exit(2)


if __name__ == "__main__":
    main()
