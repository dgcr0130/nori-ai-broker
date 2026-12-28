"""검토할 소스 파일에서 메서드의 끝, 이름이 선언된 구간, 부르는 우리 코드를 찾습니다.

언어를 해석하지 않고 괄호와 들여쓰기만 봅니다. 문자열과 주석 안의 괄호에 속지 않도록 그 내용을 빈칸으로 바꾼 사본에서 읽습니다.
"""

import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping

_NOT_DECLARED = frozenset({"new", "return", "throw", "else", "case", "yield", "await", "assert", "do", "instanceof", "typeof", "in", "of"})
_JAVA_LANG = frozenset({
    "String", "Integer", "Long", "Double", "Float", "Boolean", "Byte", "Short", "Character", "Object", "Class", "Math", "System", "Thread", "Runnable",
    "Iterable", "StringBuilder", "Number", "Enum", "Record", "Throwable", "Exception", "RuntimeException", "Error", "Void", "Process", "Runtime", "Comparable",
    "CharSequence", "AutoCloseable", "Override", "InterruptedException", "IllegalArgumentException", "IllegalStateException"})
_IMPORT = re.compile(r"\s*(?:import\b|package\b|from\s+\S+\s+import\b|\}\s*from\b)")
_LEADING = re.compile(r"\s*(?:@|\*|/\*|//|#|\"\"\")")


def masked(text: str, python: bool) -> str:
    """문자열과 주석의 내용을 같은 길이의 빈칸으로 바꾼 글입니다."""
    out, at = list(text), 0

    def blank(start, end):
        for index in range(start, min(end, len(out))):
            if out[index] != "\n":
                out[index] = " "

    while at < len(text):
        if text.startswith("#", at) if python else text.startswith("//", at):
            end = text.find("\n", at)
        elif not python and text.startswith("/*", at):
            end = text.find("*/", at + 2)
            end = end + 2 if end >= 0 else -1
        elif text[at] in "\"'" or text[at] == "`" and not python:
            quote = text[at] * 3 if text.startswith(text[at] * 3, at) and text[at] != "`" else text[at]
            end = at + len(quote)
            while end < len(text) and not text.startswith(quote, end) and (len(quote) == 3 or quote == "`" or text[end] != "\n"):
                end += 2 if text[end] == "\\" else 1
            end += len(quote) if text.startswith(quote, end) else 0
        else:
            at += 1
            continue
        end = len(text) if end < 0 else end
        blank(at, end)
        at = max(end, at + 1)
    return "".join(out)


class Source:
    """읽은 파일 하나입니다. 줄 번호는 1부터입니다. 읽지 못한 줄은 빈 줄로 둡니다."""

    def __init__(self, path: str, lines: Mapping[int, str]):
        self.path, self.python = path, path.endswith(".py")
        self.count = max(lines, default=0)
        self.lines = [lines.get(number, "") for number in range(1, self.count + 1)]
        self.text = "\n".join(self.lines)
        self.masked = masked(self.text, self.python)
        self.code = self.masked.split("\n")
        self.starts = [0]
        for line in self.lines:
            self.starts.append(self.starts[-1] + len(line) + 1)
        self.pairs, self.curly, self.round = self._brackets()
        self.first = self._first()

    def _brackets(self):
        """짝이 되는 닫는 괄호의 위치와, 줄마다 그 줄이 끝난 곳의 중괄호와 소괄호 깊이입니다."""
        pairs, open_, curly, round_, depths = {}, [], [], [], [0, 0]
        for at, char in enumerate(self.masked + "\n"):
            if char in "{([":
                open_.append((char, at))
                depths[char != "{"] += 1
            elif char in "})]" and open_ and open_[-1][0] == {"}": "{", ")": "(", "]": "["}[char]:
                pairs[open_.pop()[1]] = at
                depths[char != "}"] -= 1
            elif char == "\n":
                curly.append(depths[0])
                round_.append(depths[1])
        return pairs, curly, round_

    def _first(self) -> int:
        """앞의 라이선스, 패키지와 가져오기 다음에서 코드가 시작하는 줄입니다."""
        last, inside = 0, False
        for number, line in enumerate(self.code, 1):
            if _IMPORT.match(line) or inside:
                inside = self.curly[number - 1] > 0 or self.round[number - 1] > 0
                last = number
            elif line.strip() and self.curly[number - 1]:
                break
        first = last + 1
        while first < self.count and not self.lines[first - 1].strip():
            first += 1
        return min(first, max(self.count, 1))

    def line_of(self, position: int) -> int:
        return bisect_right(self.starts, position)

    def _ends(self, number: int, depth: int) -> bool:
        """이 줄에서 잘라도 메서드의 중간이 아닌지입니다. `depth`는 이보다 깊은 중괄호 안에서는 자르지 않는다는 뜻입니다."""
        if number >= self.count:
            return True
        if self.round[number - 1]:
            return False
        if not self.python:
            return self.curly[number - 1] <= depth and self.code[number - 1].rstrip().endswith(("}", ";", "},", "),"))
        following = next((line for line in self.code[number:] if line.strip()), "")
        indent = len(following) - len(following.lstrip())
        if indent == 0:
            return not following.startswith((")", "]", "}"))
        holder = next((line for line in reversed(self.code[:number]) if line.strip() and not line[0].isspace()), "")
        return indent == 4 and holder.startswith("class ") and re.match(r"\s*(?:async\s+def|def|class|@)", following) is not None

    def cut(self, first: int, last: int) -> int:
        """`last`를 넘지 않으면서 메서드의 중간이 아닌 가장 뒤의 줄입니다. 한 메서드가 그보다 길면 `last`입니다."""
        for depth in range(1, 4):
            for number in range(min(last, self.count), first, -1):
                if self._ends(number, depth):
                    return number
        return min(last, self.count)

    def whole(self, first: int, last: int, limit: int) -> tuple[int, int]:
        """구간에 걸친 메서드를 모두 담도록 앞뒤로 넓힌 구간입니다. 한도를 넘으면 넓히지 않습니다."""
        before = first
        while before > self.first and not self._ends(before - 1, 1):
            before -= 1
        while before < first and not self.lines[before - 1].strip():
            before += 1
        after = last
        while after < self.count and not self._ends(after, 1):
            after += 1
        if after - before + 1 <= limit:
            return before, after
        return (before, last) if last - before + 1 <= limit else (first, last)

    def member(self, name: str) -> tuple[int, int] | None:
        """이름이 선언된 구간입니다. 같은 이름이 여럿이면(오버로드) 이어진 것까지 담은 가장 앞의 구간입니다."""
        found = []
        for match in re.finditer(rf"(?<![\w.$]){re.escape(name)}(?![\w$])", self.masked):
            if (span := self._declared(match)) is not None and (not found or span[0] > found[-1][1]):
                found.append(span)
        if not found:
            return None
        first, last = found[0]
        for start, end in found[1:]:
            if any(line.strip() for line in self.lines[last:start - 1]):
                break
            last = end
        return first, last

    def _declared(self, match: re.Match[str]) -> tuple[int, int] | None:
        line = self.line_of(match.start())
        before = self.masked[self.starts[line - 1]:match.start()]
        word = re.search(r"([A-Za-z]+)\W*$", before)
        if self.python:
            return (self._above(line), self._python_end(line)) if re.fullmatch(r"\s*(?:async\s+def|def|class)\s+", before) else None
        if self.round[line - 2] if line > 1 else False:
            return None  # 여러 줄로 적은 인자 안의 이름입니다
        if before.count("(") > before.count(")") or word and word[1] in _NOT_DECLARED and not before.rstrip().endswith((")", ",")):
            return None
        after = self.masked[match.end():]
        typed = re.search(r"\b(?:class|interface|record|enum|object|type|namespace)\s+$", before) is not None
        assigned = re.match(r"\s*(?::[^=;{}]*)?=(?!=)", after) is not None and re.search(r"\b(?:const|let|var|static|readonly)\s+$|^\s*$", before) is not None
        called = re.match(r"\s*(?:<[^(){};]*>\s*)?\(", after) is not None
        shown = re.match(r"\s*:\s*(?:async\s*)?(?:\(|function\b)", after) is not None
        if not (typed or assigned or called or shown):
            return None
        body, at = None, match.end()
        while at < len(self.masked):
            char = self.masked[at]
            if char in "([":
                at = self.pairs.get(at, len(self.masked))
            elif char == "{":
                body = at
                break
            elif char == ";" or char == "}" or char == "\n" and called and re.match(r"\s*[\w@}]", self.masked[at:]) and not re.match(
                    r"\s*(?:throws\b|:|=>|\{)", self.masked[at:]):
                break
            at += 1
        if body is None and not (assigned and at < len(self.masked) and self.masked[at] == ";"):
            return None
        end = self.pairs.get(body, len(self.masked) - 1) if body is not None else at
        if assigned and body is not None and (tail := re.match(r"[\s\w.,)\]}]*?;", self.masked[end:])) and "\n\n" not in tail[0]:
            end += len(tail[0]) - 1
        return self._above(line), self.line_of(end)

    def _python_end(self, line: int) -> int:
        indent = len(self.code[line - 1]) - len(self.code[line - 1].lstrip())
        last = line
        for number in range(line + 1, self.count + 1):
            code = self.code[number - 1]
            if code.strip() and not self.round[number - 2] and len(code) - len(code.lstrip()) <= indent and not code.lstrip().startswith((")", "]", "}")):
                break
            last = number if self.lines[number - 1].strip() else last
        return last

    def _above(self, line: int) -> int:
        """선언 바로 위에 붙은 설명, 주석 표시와 반환형까지 거슬러 올라간 첫 줄입니다."""
        while line > 1:
            above, code = self.lines[line - 2], self.code[line - 2].strip()
            inside = above.strip() and not code  # 주석이나 문자열만 있는 줄입니다
            if not above.strip() or not (inside or _LEADING.match(above) or not self.python and code and not code.endswith((";", "{", "}", ",", ")"))
                                         or code.startswith("@")):
                break
            line -= 1
        return line

    # ------------------------------------------------------------ 부르는 우리 코드

    def called(self, first: int, last: int) -> list[str]:
        """이 구간이 부르는, 이 파일 밖의 우리 코드를 많이 부른 것부터 둡니다. `클래스.메서드`이고, 여러 메서드를 부르면 클래스이거나 함수 이름입니다."""
        code = "\n".join(self.code[first - 1:last])
        if self.path.endswith((".java", ".kt", ".kts", ".groovy", ".scala")):
            return self._java_calls(code)
        return self._function_calls(code)

    def _java_calls(self, code: str) -> list[str]:
        package = re.search(r"^\s*package\s+([\w.]+)", self.masked, re.M)
        own = ".".join(package[1].split(".")[:2]) + "." if package else None
        imported = {name.rpartition(".")[2]: name for name in re.findall(r"^\s*import\s+(?:static\s+)?([\w.]+)\s*;?", self.masked, re.M)}
        declared = set(re.findall(r"\b(?:class|interface|record|enum|object)\s+([A-Z]\w*)", self.masked))

        # 가져오지 않은 이름은 같은 패키지의 것입니다. 남의 패키지를 통째로 가져왔으면 어느 쪽인지 알 수 없습니다.
        others = any(name.endswith(".") and (own is None or not name.startswith(own)) for name in imported.values())

        def ours(name):
            return name not in _JAVA_LANG | declared and (own is not None and imported[name].startswith(own) if name in imported else not others)

        types = {variable: name for name, variable in re.findall(r"\b([A-Z]\w*)(?:<[^;=(){}]*>)?\s+([a-z]\w*)\s*(?=[;=,):])", self.masked) if ours(name)}
        types |= {variable: name for variable, name in re.findall(r"\b([a-z]\w*)\s*:\s*([A-Z]\w*)", self.masked) if ours(name)} if self.path.endswith((".kt", ".kts")) else {}
        found, methods = Counter(), {}
        for owner, method in re.findall(r"\b(?:this\.)?([A-Za-z]\w*)\s*\.\s*([a-z]\w*)\s*\(", code):
            owner = types.get(owner) or (owner if owner[0].isupper() and any(map(str.islower, owner)) and ours(owner) else None)
            if owner is not None:
                found[owner] += 1
                methods.setdefault(owner, []).append(method)
        return [f"{name}.{methods[name][0]}" if len(set(methods[name])) == 1 else name for name, _ in found.most_common()]

    def _function_calls(self, code: str) -> list[str]:
        names = set()
        if self.python:
            root = next((part for part in self.path.split("/")[:-1] if part not in {"src", "lib"}), None)
            for origin, listed in re.findall(r"^\s*from\s+(\S+)\s+import\s+(\([^)]*\)|[^\n]+)", self.masked, re.M):
                if origin.startswith(".") or root is not None and origin.split(".")[0] == root:
                    names |= set(re.findall(r"(\w+)(?:\s+as\s+\w+)?\s*(?:,|\)|$)", listed.strip("()\n ")))
        else:
            for listed, origin in re.findall(r"^\s*import\s+(?:type\s+)?([^;'\"]+?)\s+from\s+['\"]([^'\"]+)['\"]", self.text, re.M):
                if re.match(r"\.{1,2}/|[@~]/|src/", origin):
                    names |= {name for name in re.findall(r"[A-Za-z_$][\w$]*", listed) if name not in {"type", "as", "default"}}
        found = Counter(name for name in re.findall(r"(?<![\w.$])([A-Za-z_]\w*)\s*(?:<[^(){};]*>\s*)?\(", code) if name in names)
        found.update(name for name in re.findall(r"<([A-Z]\w*)[\s/>]", code) if name in names)
        return [name for name, _ in found.most_common() if len(name) >= 3]
