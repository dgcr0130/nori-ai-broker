"""27B가 적은 변경을 질문과 지금 모델에 대조해, TC에 보낼 변경과 되물을 말을 정합니다.

이름과 값이 질문이나 지금 모델에 있는지와 TC가 받을 모양인지만 봅니다. 말투로 27B의 답을 의심하지 않습니다. 저장은 사용자가 전후 값을 보고 정합니다.
"""

import json
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass

from .model_change_before import key_of, saved_changes, unsaved
from .model_change_context import TEMPLATE, ModelContext, Row, compact
from .model_change_edits import (
    SOURCES, condition_text, expected_value, field_source, field_value, filter_text, leaves, same_value, separator, split_source, tokens, used_sources, with_conditions, with_leaf, with_text,
    with_token, without_leaves, without_text, without_token,
)
from .model_change_request import MAX_CHANGES, OUTSIDE, asked_kinds, asked_rows, evidence, made_name, meant, refused_before
from .model_change_words import (
    ARROW, EVERY, NAMES, NUMBERED, SECRET_VALUES, actions_of, bare, counted, guesses, in_unit, joined_time, likeness, named, names_in, near, places, ranged, respelled,
    says_no, says_yes, spoken, spoken_block, unit_in, with_called,
)
from .registration import ModelChangeRules

ACTIONS = "추가할지, 수정할지, 삭제할지"
LIST_COLUMNS = {"reportides": "variableId", "eventides": "reportId"}  # 번호를 쉼표로 이어 적는 칸
LISTED = {"variableId": "variableides", "reportId": "reportides"}  # 목록에 적는 번호의 종류
NUMBERS = {"startAddress", "readCount", "pollPeriodMs", "wordOffset", "bitIndex"}  # 수만 넣는 칸
COUNTS = NUMBERS | {"value", "orderRule", "length", "byteIndex", "scale"}  # 지금 값이 수이면 수만 넣는 칸
SIZES = {"greater_than_or_equal", "less_than_or_equal", "greater_than", "less_than"}
ALIKE = 0.8  # 잘못 적은 이름으로 볼 만큼 닮은 정도. EVT_09와 EVT_009는 0.92입니다
# 다른 행과 같게 할 칸을 부르는 말과, 그 칸을 고치는 조각의 종류입니다.
LIKENED = {"workflow": {"workflowFilter": r"조건|필터", "actionDataIndex": r"필드", "dcopItems": r"DCOP|수집\s*항목"}, "mdf": {"template": r"본문|템플릿", "fields": r"필드"},
           "reportides": {"variableId": r"변수"}, "eventides": {"reportId": r"리포트|레포트|report"}}
PART_KINDS = {"workflow": {"workflowFilter": {"condition"}, "actionDataIndex": {"field"}, "dcopItems": {"dcop"}}, "mdf": {"template": {"text"}, "fields": {"field"}},
              "reportides": {"variableId": {"item"}}, "eventides": {"reportId": {"item"}}}
POINTS = {TEMPLATE: "mdf", "eventId": "eventides"}  # 다른 행의 이름을 넣는 칸과 그 종류
WHICH_UNIT = "어떤 단위의 수로 넣을지"
_NAMELIKE = {"actionName", "variableId", "reportId", "eventId", "transactionId", "calculationRule", TEMPLATE}  # 다른 것의 이름이나 번호를 넣는 칸
# "A랑 같게"처럼 견주는 말입니다.
_LIKE = r"(?:(?:와|과|이?랑|하고)\s*(?:\S+\s*)?(?:같|똑|동일|맞[추춰])|처럼|만큼|대로|(?:의\s*)?값\s*(?:으로|이랑|과|하고)\s*(?:똑같이\s*)?(?:맞|같|통일))"
# "trim 처리만 없애고", "원문 그대로"처럼 값을 다듬지 말라는 말입니다. "공백 없애고"는 다듬으라는 말입니다.
_UNWORKED = re.compile(r"(?:trim|트림|다듬\S*|가공|변환|(?:공백|앞뒤)\S*\s*(?:제거|자르\S*|없애\S*|처리)|대문자\S*|소문자\S*|upper|lower|substring\S*)\s*(?:처리|변환|적용|기능)?\s*(?:은|는|을|를|만|도)?\s*"
                       r"(?:없애|빼|떼|제거|삭제|지워|지우|없이|하지\s*(?:말|마|않)|안\s*하|말고|풀)|(?:원문|원본|있는)\s*그대로|(?:원문|원본)(?:으로|로)", re.I)


def strings(value) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for part in value.values():
            yield from strings(part)
    elif isinstance(value, (list, tuple)):
        for part in value:
            yield from strings(part)


@dataclass(frozen=True)
class Checked:
    changes: tuple[dict, ...] = ()  # TC에 보낼 모양
    missing: tuple[str, ...] = ()  # 되물을 말
    refused: tuple[str, ...] = ()  # 할 수 없는 이유
    absent: tuple[str, ...] = ()  # 이 모델에 없는 종류
    outside: tuple[str, ...] = ()  # 모델의 내용이 아닌 것
    several: bool = False  # 한 번에 만들 수 있는 수를 넘었는지
    saved: bool = False  # 앞에서 보여 준 변경안이 지금 모델에 이미 저장되어 있는지
    kept: frozenset = frozenset()  # 그 가운데 이번에 다시 적지 않아 그대로 두는 행
    notes: tuple[str, ...] = ()  # 변경안과 함께 알릴 말. 이미 그 값인 행, 말하지 않았지만 고른 행과 불렀지만 넣지 않은 이름입니다


class _Stop(Exception):
    """이 변경을 더 볼 수 없습니다. 이유는 이미 적었습니다."""


class _Check:
    def __init__(self, context: ModelContext, change: Mapping, rules: ModelChangeRules, items: Iterable[Mapping] = ()):
        self.live, self.saved = context, saved_changes(context, change.get("before"))  # 지금 모델과, 그 안에 이미 저장된 앞 변경안
        self.kept = self.saved.keys | self.saved.gone if self.saved else frozenset()  # 이미 저장되어 있는데 27B가 다시 적지 않은 행
        context = self.saved.context if self.saved else context
        self.context, self.rules, self.model = context, rules, change["model"]
        self.items = [item | {"name": name} if (name := self.without_kind(item)) else item for item in items]  # 27B가 적은 변경
        self.sources = used_sources((row.json("actionDataIndex") for row in context.of("workflow")), (row.json("workflowFilter") for row in context.of("workflow")))
        self.replied = [(reply, answer) for reply, answer in zip(change["replies"], change["questions"][1:]) if isinstance(reply, str)]  # 되물은 글과 그 답
        self.reply = change["replies"][-1] if change["replies"] and len(change["questions"]) > 1 and isinstance(change["replies"][-1], str) else ""  # 바로 앞에 되물은 글
        self.last, self.agreed, self.denied = change["request"] or change["questions"][-1], "", ""
        self.answered(change["questions"])
        self.text = "\n".join([*change["questions"], *filter(None, [self.agreed])])
        self.asked = "\n".join([*change["questions"][:-1], self.last])
        self.spans: list[list[str]] = []  # "A_1부터 A_4까지"로 부른 이름들
        self.spread()
        self.fields = {name for row in context.of("workflow") for name in ((row.json("actionDataIndex") or {}).get("fields") or {})} | {
            field["name"] for row in context.of("mdf") for field in row.json("fields") or []}
        self.respell()
        # 화살표는 "에서"로 읽습니다.
        self.plain = with_called(self.asked, {*(row.name for row in context.rows), *(item["name"] for item in self.items if item["name"])})
        self.messages = [node for node in context.nodes if rules.kinds[node].message]
        self.made: dict[tuple, dict] = {}
        self.missing: list[str] = []
        self.refused: list[str] = []
        self.absent: list[str] = []  # 이 모델에 없는 종류
        self.touched: list[Row] = []  # 바꾸거나 본뜬 행
        self.used: set[str] = set()  # 값을 옮겨 온 다른 행의 이름
        self.guessed: list[str] = []  # 질문이 이름을 말하지 않았지만 27B가 고른 행
        self.unfit: list[str] = []  # 이 통신 방식에는 없는 칸
        self.unchanged: list[tuple[str, str]] = []  # 이미 그 값인 행의 (거절하는 글, 함께 알리는 글)

    def answered(self, questions) -> None:
        """되물은 것에 "네"나 "둘 다요"라고 답했으면, 되물은 글에 적은 짐작이나 이름은 사용자가 말한 것입니다."""
        shown = " ".join(guesses(self.reply))
        if says_no(self.last):
            self.denied = shown
        elif says_yes(self.last):
            self.agreed = shown
        elif self.reply and len(self.last) <= 30 and EVERY.search(self.last):
            before = "\n".join(questions)
            listed = {row.name for row in self.context.rows if spoken(row.name, self.reply) and not spoken(row.name, before)}
            if listed <= {(item["name"] or "").strip() for item in self.items}:
                self.agreed = " ".join(sorted(listed))
        if self.agreed:
            self.last = f"{self.last.rstrip(' .')}. {self.agreed}"

    def spread(self) -> None:
        """범위로 부른 이름은 그 사이의 이름을 모두 부른 것으로 읽습니다."""
        held = {row.name for row in self.context.rows}
        asked, self.spans = ranged(self.asked, held)
        if self.spans:
            self.asked, self.last, self.text = asked, ranged(self.last, held)[0], ranged(self.text, held)[0]

    def respell(self) -> None:
        """27B가 고른 이름을 질문이 `mes track out`처럼 띄어 쓰거나 기호를 빼고 불렀으면, 질문을 모델의 표기로 읽습니다. 새 이름은 그대로 둡니다."""
        rows = {node: {row.name for row in self.context.of(node)} for node in self.context.nodes}
        owners, inner = {row.owner for row in self.context.rows if row.owner}, self.sources.keys() | self.fields | rows.get("dcop-itemes", set())
        wanted = [(name, rows[item["kind"]]) for item in self.items for name in (item["name"], item["same_as"])] + [(item.get("owner"), owners) for item in self.items] + [
            (split_source(name)[1], inner) for item in self.items for part in item.get("parts") or [] if part["kind"] != "text" for name in (part["name"], part.get("source")) if name]
        every = set().union(*rows.values()) | inner
        for name, held in dict.fromkeys((name.strip(), frozenset(held)) for name, held in wanted if name and name.strip()):
            same = [other for other in held if bare(other) == bare(name)]
            if len(same) != 1 or spoken(same[0], self.text) or held == inner and NAMES.fullmatch(name) and spoken(name, self.text):
                continue  # 질문에 적힌 그대로인 필드는 비슷한 이름이 모델에 있어도 새 이름일 수 있습니다
            asked = respelled(self.asked, same[0], every)
            if asked != self.asked:
                self.last, self.asked = respelled(self.last, same[0], every), asked
                self.text += f"\n{same[0]}"

    def ask(self, line, stop=True):
        if line not in self.missing:
            self.missing.append(line)
        if stop:
            raise _Stop

    def refuse(self, line):
        if line not in self.refused:
            self.refused.append(line)
        raise _Stop

    def label(self, node):
        return self.rules.kinds[node].label

    def kind_words(self) -> str:
        return "|".join(f"(?:{pattern.pattern})" for pattern in (self.rules.message, *(kind.pattern for kind in self.rules.kinds.values())))

    def liked(self, name) -> bool:
        """ "A랑 같게", "A 복사해서"의 A처럼 견주거나 본뜨라고 부른 이름인지입니다."""
        after = rf"\s*번?\s*(?:(?:{self.kind_words()})\s*)*(?:{_LIKE}|(?:[을를]\s*)?(?:그대로\s*)?(?:{self.rules.copy.pattern}))"
        return any(re.match(after, self.plain[place.end():], re.I) for place in places(name, self.plain))

    def siblings(self, node, name) -> list[Mapping]:
        """27B가 이 이름으로 적은 변경들입니다."""
        return [item for item in self.items if item["kind"] == node and (item["name"] or "").strip().casefold() == name.casefold()]

    def every(self) -> bool:
        return EVERY.search(self.plain) is not None

    def without_kind(self, item) -> str | None:
        """ "DCOP TEMP_AVG"처럼 종류까지 이름에 적은 것이면, 고치거나 지울 행의 이름입니다."""
        kind, name = self.rules.kinds[item["kind"]], (item["name"] or "").strip()
        nodes = [node for node in self.context.nodes if self.rules.kinds[node].message] if kind.message else [item["kind"]]
        held = {row.name for node in nodes for row in self.context.of(node)}
        found = re.match(rf"(?:{re.escape(kind.label)}|{kind.pattern.pattern})\s+", name, re.I)
        return name[found.end():] if item["action"] != "ADD" and name not in held and found and name[found.end():] in held else None

    # ------------------------------------------------------------ 행 찾기

    def rows(self, node, name) -> list[Row]:
        """이름이 같은 행입니다. 없으면 대소문자만 다른 행입니다."""
        rows = self.context.of(node)
        return [row for row in rows if row.name == name] or [row for row in rows if row.name.casefold() == name.casefold()]

    def new_messages(self, name) -> list[Mapping]:
        """같은 요청에서 더하는, 그 이름의 메시지들입니다."""
        return [item for item in self.items if self.rules.kinds[item["kind"]].message and item["action"] == "ADD" and (item["name"] or "").strip().casefold() == name.casefold()]

    def copied_message(self, name) -> str | None:
        """같은 요청에서 같은 이름의 메시지를 본떠 더하고 있고, 본뜬 메시지에 Flow가 있으면 그 이름입니다. 메시지만 복사하라고 했으면 아닙니다."""
        likes = [] if self.message_only() else [like for item in self.new_messages(name) if (like := self.said_like(item)) and self.rows("workflow", like)]
        return likes[0] if likes else None

    def message_only(self) -> bool:
        return re.search(r"(?:메시지|메세지|목록에|이름)만", self.plain) is not None

    def said_like(self, item) -> str | None:
        """본뜨라고 말한 행의 이름이며, 질문에 적힌 표기입니다."""
        like = spoken((item["same_as"] or "").strip(), self.text)
        if like is None and item["action"] == "ADD":  # 본뜨라고 부른 것이 하나로 분명하면 그것입니다
            called = {row.name for row in self.context.of(item["kind"]) if row.name.casefold() != (item["name"] or "").strip().casefold() and self.liked(row.name)}
            like = called.pop() if item["same_as"] and len(called) == 1 else None
        named_now = like and like.casefold() != (item["name"] or "").strip().casefold()
        return like if like and (self.rules.copy.search(self.plain) or named_now and item["action"] == "ADD" and self.rows(item["kind"], like)) else None

    def number(self, item) -> str | None:
        """이름을 비워 적은 답에서, 요청이 그 종류의 번호를 하나만 불렀고 다른 변경이 쓰지 않은 그 번호입니다."""
        if item["kind"] not in NUMBERED:
            return None
        kind, joined = self.rules.kinds[item["kind"]].pattern.pattern, r"\s*(?:번\s*)?(?:,|·|/|와|과|이랑|랑|하고|및)\s*"
        after = re.findall(rf"(?:{kind})\s*(?:ID|번호)?\s*(\d+(?:{joined}\d+)*)(?![A-Za-z0-9_]|\.\d)", self.plain, re.I)
        before = re.findall(rf"(?<![A-Za-z0-9_.])(\d+(?:{joined}\d+)*)\s*번?\s*(?:{kind})(?!\s*\d)", self.plain, re.I)
        found = {number for text in after + before for number in re.findall(r"\d+", text)}
        used = {(other["name"] or "").strip() for other in self.items if other is not item and other["kind"] == item["kind"]}
        return found.pop() if len(found) == 1 and not found & used else None

    def called(self, item) -> str | None:
        """이름을 비워 적은 답에서, 요청이 그 종류의 있는 행을 하나만 불렀고 다른 변경이 쓰지 않은 그 이름입니다."""
        node = item["kind"]
        used = {(other["name"] or "").strip().casefold() for other in self.items if other is not item and other["kind"] == node}
        found = {rows[0].name for name in names_in(self.asked, self.rules) if (rows := self.rows(node, name)) and name.casefold() not in used and not any(
            re.match(r"\s*(?:(?:[을를]\s*)?(?:복사|복제|참고|본[떠뜨따])|처럼|같이|(?:와|과|랑)\s*(?:같|똑)|말고|대신)", self.plain[place.end():]) for place in places(name, self.plain))}
        if len(found) != 1:
            return None
        name = found.pop()
        if item["action"] == "ADD" and not self.within(item, node, name):
            return None
        if item["action"] == "REMOVE" and any(row.name == name and row.node != node for row in self.context.rows) and not self.beside(node, name):
            return None  # 같은 이름의 메시지를 지우라는 말일 수 있습니다
        return name

    def beside(self, node, name) -> bool:
        return any(re.match(rf"\s*(?:{self.rules.kinds[node].pattern.pattern})", self.plain[place.end():], re.I) for place in places(name, self.plain))

    def message_kind(self, action, node, name, like) -> str:
        """메시지의 종류를 정합니다. 요청이 말하지 않았고 모델에도 근거가 없으면 되묻습니다."""
        held = [found for found in self.messages if self.rows(found, name)]
        if action != "ADD" and not held and "mdf" in self.context.nodes and self.rows("mdf", name):
            return "mdf"
        if action != "ADD" and len(held) == 1:
            return held[0]  # 있는 행을 바꾸거나 지울 때는 그 행이 있는 표가 분명합니다
        if not held and (gone := self.gone(name)):
            self.absent.append(self.label(gone))
            raise _Stop
        if len(self.messages) == 1:
            return self.messages[0]
        said = {found for found in self.messages if self.rules.kinds[found].pattern.search(self.plain)
                or self.rules.kinds[found].names and self.rules.kinds[found].names.fullmatch(name)}
        shaped = {found for found in self.messages if self.rules.kinds[found].names and self.rules.kinds[found].names.fullmatch(name)}
        if len(shaped) == 1:
            return shaped.pop()
        if len(said) == 1:
            return said.pop()
        if node in said:
            return node
        like = like or next((like for item in self.items if item["kind"] == "workflow" and (item["name"] or "").strip().casefold() == name.casefold() and (like := self.said_like(item))), None)
        likes = [found for found in self.messages if like and self.rows(found, like)]
        if len(likes) == 1:
            return likes[0]
        if len(held) == 1:
            return held[0]
        if action != "ADD" and not held:
            return node  # 어느 표에도 없는 이름입니다
        self.ask(f"{named(name, '은', '는')} {'인가요, '.join(map(self.label, self.messages))}인가요?")

    def gone(self, name) -> str | None:
        """요청이 말한 메시지의 종류가 이 모델에 없으면 그 종류입니다."""
        def said(node):
            kind = self.rules.kinds[node]
            return kind.pattern.search(self.plain) is not None or kind.names is not None and kind.names.fullmatch(name) is not None

        return next((node for node, kind in self.rules.kinds.items() if kind.message and node not in self.messages and said(node)), None) if not any(map(said, self.messages)) else None

    def owner(self, item, node, name, action, likes) -> str | None:
        """Flow의 업무나 레지스터의 그룹입니다."""
        label = self.rules.kinds[node].owner
        if label is None:
            return None
        rows = self.rows(node, name)
        owners = list(dict.fromkeys([row.owner for row in self.context.of(node)] + ([row.name for row in self.context.of("plc-group")] if node == "plc-register" else [])
                                    + [key[3] for key in self.made if key[0] == "plc-group" and node == "plc-register"]))
        if item.get("owner") and (said := spoken(item["owner"], self.text)):
            return _spelled(said, owners)
        if len(rows) > 1 and item.get("owner") and {row.owner for row in rows} <= {(other.get("owner") or "").strip() for other in self.siblings(node, name)}:
            return item["owner"].strip()  # "둘 다요"에 후보를 모두 적었습니다
        if len(rows) > 1:
            by_action = [row for row in rows if row.values.get("actionName") and spoken(row.values["actionName"], self.asked)]
            rows = by_action if len(by_action) == 1 else rows
        if len(rows) == 1:
            return rows[0].owner
        if chosen := self.singled(rows, "owner", item.get("owner")):
            return chosen.owner
        if rows:
            self.ask(f"{self.label(node)} {named(name, '은', '는')} {label} {'·'.join(row.owner for row in rows)}에 모두 있습니다. 어느 {label}인지 알려 주세요.")
        if len(found := {row.owner for row in likes}) == 1:
            return found.pop()
        whole = self.context.whole(node) and (node != "plc-register" or self.context.whole("plc-group"))
        if len(owners) == 1 and whole:
            return owners[0]
        self.ask(f"{self.label(node)} {named(name, '을', '를')} 넣을 {label} 이름을 알려 주세요." + (f" 지금은 {named('·'.join(owners), '이', '가')} 있습니다." if owners else ""))

    def type(self, item, node, name, likes) -> str | None:
        types = self.rules.kinds[node].types
        if types is None:
            return None
        said = [found for found, pattern in types.items() if pattern.search(self.plain)]
        if item.get("type") in said:
            return item["type"]
        rows = self.rows(node, name)
        if len(said) == 1 and (not rows or any(row.type == said[0] for row in rows)):
            return said[0]
        if len(rows) == 1:
            return rows[0].type
        if not rows and len(found := {row.type for row in likes}) == 1:
            return found.pop()
        if rows and item.get("type") and {row.type for row in rows} <= {other.get("type") for other in self.siblings(node, name)}:
            return item["type"]
        if chosen := self.singled(rows, "type", item.get("type")):
            return chosen.type
        self.ask(f"{self.label(node)} {name}의 종류가 {', '.join(row.type for row in rows) or ', '.join(types)} 가운데 무엇인지 알려 주세요.")

    def singled(self, rows, field, wanted) -> Row | None:
        """이름이 같은 행 가운데 질문이 설명이나 칸의 값으로 부른 하나입니다. 27B가 다른 것을 골랐으면 None입니다. "챔버 압력 말고"는 그 행이 아니라는 말입니다."""
        said = re.sub(r"[^.,!?\n]*?(?:말고|아니라|아니고|대신)", " ", self.plain)

        def score(row):
            return evidence(row, said) + sum(1 for column, value in row.values.items() if value and column != "description" and spoken(value, said))

        best = [row for row in rows if score(row) and all(score(other) < score(row) for other in rows if other is not row)]
        return best[0] if best and wanted in {None, getattr(best[0], field)} else None

    # ------------------------------------------------------------ 값

    def value(self, node, column, value, name) -> str | None:
        """칸에 넣을 값입니다. 질문이나 지금 모델에 근거가 없으면 되묻습니다."""
        spec = self.rules.kinds[node].columns[column]
        shown = f"{self.label(node)} {name}의 {spec.label}"
        if value is None or not value.strip():
            if self.rules.clear.search(self.plain):
                return None
            self.ask(f"{shown}에 넣을 새 값을 알려 주세요.")
        value = value.strip()
        if any(secret in value for secret in SECRET_VALUES):
            self.ask(f"{shown}에 넣을 글자를 그대로 알려 주세요.")
        if spec.values:
            found = next((known for known in spec.values if known.casefold() == value.casefold()), None)
            if found is None:
                self.ask(f"{named(shown, '을', '를')} {', '.join(spec.values)} 가운데 무엇으로 할지 알려 주세요.")
            return found
        if column == "template":
            if (block := spoken_block(value, self.text)) is None:
                if self.same(node, column, value, name):
                    return value
                self.ask(f"{shown}에 넣을 글자를 그대로 알려 주세요.")
            return self.whole_block(block, shown)
        now = self.now(node, column, name)
        amount = re.fullmatch(r"-?\d+(?:\.\d+)?", now or "") is not None and column in COUNTS  # 지금 값이 수인 칸입니다
        if column in NUMBERS or amount:
            value = counted(value)
        number = re.fullmatch(r"-?\d+(?:,\d{3})*(?:\.\d+)?", value)
        if column in NUMBERS and not number and in_unit(value, self.asked, spec.unit) is None:
            self.ask(f"{shown}에 넣을 수를 알려 주세요.")
        plain = value.replace(",", "") if number and re.fullmatch(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?", value) else value
        unit = spec.unit or self.unit(node, name) or (unit_in(self.last) if WHICH_UNIT in self.reply else unit_in(self.asked, told=True))
        counts = column in COUNTS and (now is None or amount or column in NUMBERS)
        joined = joined_time(plain, self.asked) if counts else None
        if counts and unit is None and (timed := joined or in_unit(plain, self.asked, None)) and (joined or not self.unitless(plain)):
            said = joined[0] if joined else timed[1]
            self.ask(f"{shown}에 {named(said, '을', '를')} {WHICH_UNIT} 알려 주세요(초, 밀리초, 분)." + (f" 지금 값은 {now}입니다." if now else ""))
        if (joined or joined_time(plain, self.asked) is None) and (turned := in_unit(plain, self.asked, unit)) is not None:
            return turned[0]
        part = number and re.search(rf"(?<![\d,]){re.escape(plain)}(?:,\d{{3}})+(?!\d)", self.asked) and len(places(plain, self.asked)) < 2  # `7,000`의 7입니다
        found = spoken(plain, self.text)
        if found and column in _NAMELIKE and re.search("[가-힣]", found) and not re.search("[가-힣]", now or ""):
            self.ask(f"{shown}에 넣을 이름을 알려 주세요." + (f" 지금은 {now}입니다." if now else ""))  # "구버전"처럼 이름이 아니라 설명한 말입니다
        if found and part:
            self.ask(f"{shown}에 넣을 새 값을 알려 주세요.")
        if found and amount and not number and column not in NUMBERS and not self.insisted(found):
            again = "" if re.search(r"\d", found) else f" 글자 그대로 넣으려면 {named(found, '을', '를')} 다시 말씀해 주세요."
            self.ask(f"{named(shown, '은', '는')} 지금 {now}입니다. 새로 넣을 값을 수로 알려 주세요.{again}")
        if found and found != plain and any(row.values.get(column) == plain for row in self.rows(node, name)):
            return plain  # 지금 값을 그대로 적은 것이라, 질문에 대소문자만 다르게 나온 글로 바꾸지 않습니다
        if found:
            return found.replace(",", "") if number else found
        if (same := self.same(node, column, value, name)) is not None:
            return same
        if column in POINTS and any(row.name == value for row in self.context.of(POINTS[column])) and not spoken(value, self.denied):
            self.ask(f"{shown}에 {named(value, '을', '를')} 넣는 것이 맞는지 알려 주세요.")
        self.ask(f"{shown}에 넣을 글자를 그대로 알려 주세요.")

    def unitless(self, value) -> bool:
        """시간 단위를 붙이지 않고도 말한 수인지입니다."""
        return any(in_unit(value, self.asked[place.start():place.end() + 8], None) is None for place in places(value, self.asked))

    def now(self, node, column, name) -> str | None:
        """그 행의 지금 값입니다. 같은 이름의 행이 여럿이면 첫 행의 것입니다."""
        row = next(iter(self.rows(node, name)), None)
        return row.values.get(column) if row else None

    def insisted(self, value) -> bool:
        """수를 넣던 칸에 글자를 넣겠다고, 되물은 뒤에 다시 말했는지입니다."""
        return re.search(r"\d", value) is None and "\n" in self.asked and spoken(value, self.last) is not None and len(places(value, self.asked)) > 1

    def whole_block(self, block, shown) -> str:
        """본문의 일부 줄만 적은 답이면 질문에서 이어지는 줄까지 넣습니다. 어디까지인지 분명하지 않으면 되묻습니다."""
        lines = [line.rstrip() for line in self.text.splitlines()]
        size = block.count("\n") + 1
        at = next((index for index in range(len(lines)) if "\n".join(lines[index:index + size]).strip() == block.strip()), None)
        if at is None:
            return block
        for line in lines[at + size:]:
            if not line.strip() or not re.search(r"[={}<>|:]", line):
                break
            if re.search("[가-힣]", line) or not re.search(r"[={}<>|:]", ARROW.sub(" ", line)):  # 화살표만 있는 줄은 다른 값을 바꾸라는 말일 수 있습니다
                self.ask(f"{named(shown, '이', '가')} 어디까지인지 알려 주세요. 본문만 따로 적어 주시면 됩니다.")
            block += f"\n{line}"
        return block

    def unit(self, node, name) -> str | None:
        """파라미터의 설명이나 이름에 적힌 시간 단위입니다."""
        row = next(iter(self.rows(node, name)), None)
        text = f"{(row.values.get('description') if row else None) or ''} {name}"
        if re.search(r"\(\s*ms\s*\)|밀리\s*초|(?<![A-Za-z])ms(?![A-Za-z])|_MS(?![A-Za-z])", text, re.I):
            return "ms"
        if re.search(r"\(\s*초\s*\)|(?<![가-힣])초(?![가-힣])|_SEC(?:ONDS?|S)?(?![A-Za-z])", text, re.I):
            return "s"
        if re.search(r"\(\s*분\s*\)|(?<![가-힣])분(?![가-힣])|_MIN(?:UTES?|S)?(?![A-Za-z])", text, re.I):
            return "m"
        return "h" if re.search(r"\(\s*시간\s*\)|_HOURS?(?![A-Za-z])", text, re.I) else None

    def same(self, node, column, value, name) -> str | None:
        """지금 모델의 다른 행이 같은 칸에 가진 값입니다. "A를 B와 같은 값으로"의 B처럼 질문이 부른 행은 견준 것으로 적어 둡니다."""
        held = [row for row in self.context.of(node) if row.name != name and row.readable(column) and (row.template if column == TEMPLATE else row.values.get(column)) == value]
        found = [row for row in held if spoken(row.name, self.asked)]
        self.touched += found
        self.used |= {row.name for row in found}
        return value if held else None

    # ------------------------------------------------------------ 변경 하나

    def each(self, item) -> None:
        """변경 하나를 봅니다. 앞에서 보여 준 변경안이 이미 저장되어 있으면 저장하기 전의 모델에서 읽고, 지우거나 이미 더한 행을 고치라는 것만 지금 모델에서 읽습니다."""
        removing = item["action"] == "REMOVE" and not item.get("parts")
        if self.saved and removing and (done := self.among(item, self.saved.gone)) and not self.among(item, {row.key for row in self.live.rows}, exact=True):
            self.kept -= done
            return
        added = {} if self.saved is None else self.saved.keys - {row.key for row in self.saved.context.rows}
        if self.saved and (removing or item["action"] != "ADD" and self.among(item, added)):
            self.context = self.live
        try:
            self.change(item)
        finally:
            self.context = self.saved.context if self.saved else self.live

    def among(self, item, keys, *, exact=False) -> set[tuple]:
        """행들(`keys`) 가운데 27B가 적은 변경이 부른 것입니다. 메시지는 어느 표에 있든 봅니다. 업무나 종류를 적지 않았으면 이름만 보고, `exact`이면 그것까지 같아야 합니다."""
        name, message = bare(item["name"] or ""), self.rules.kinds[item["kind"]].message
        said = item.get("owner"), item.get("type")
        return {key for key in keys if bare(key[3]) == name and (key[0] == item["kind"] or message and self.rules.kinds[key[0]].message)
                and (said == key[1:3] if exact else all(one in {None, other} for one, other in zip(said, key[1:3])))}

    def change(self, item) -> None:
        action, node, raw = item["action"], item["kind"], (item["name"] or "").strip().strip("'\"‘’“”")
        like = self.said_like(item)
        raw = raw or self.number(item) or self.called(item) or ""
        if action != "ADD" and raw and not self.rows(node, raw) and len(same := {row.name for row in self.context.of(node) if bare(row.name) == bare(raw)}) == 1:
            raw = same.pop()  # 질문에 띄어 적은 그대로 옮긴 이름입니다
        if action == "REMOVE" and item.get("parts"):
            action, item = "SET", item | {"action": "SET"}  # 행 안의 것을 빼라는 말을 행의 삭제로 적었습니다
        beside = node == "workflow" and action != "REMOVE" and raw and not self.rows(node, raw) and self.new_messages(raw)
        if beside:
            action, like = "ADD", like or self.copied_message(raw)  # 새 메시지의 Flow를 따로 말했습니다
        if not raw or raw in SECRET_VALUES:
            self.ask(f"{self.label(node)}의 이름을 알려 주세요.")
        if self.rules.kinds[node].message:
            new = action == "SET" and actions_of(raw, self.plain, self.rules) == {"ADD"} and not any(self.rows(found, raw) for found in self.messages)
            node = self.message_kind("ADD" if new else action, node, raw, like)
        written = spoken(raw, self.text)
        rows = self.rows(node, written or raw)
        if len(names := {row.name for row in rows}) > 1:
            self.ask(f"{self.label(node)} {'·'.join(sorted(names))} 가운데 어느 것인지 대소문자까지 그대로 알려 주세요.")
        if written is None and (not rows or action == "ADD") or not rows and re.fullmatch(self.kind_words(), written, re.I):  # "DCOP 항목 하나 추가해 주세요"의 DCOP를 이름으로 적었습니다
            self.ask(f"{self.label(node)}의 이름을 알려 주세요.")
        name = rows[0].name if rows else written
        self.guessed += [name] * (written is None and name not in self.guessed)
        verbs = actions_of(name, self.plain, self.rules)
        if not rows and (action == "ADD" or "ADD" in verbs) and name.casefold() in {called.casefold() for called in (self.model, self.context.name, self.context.parent) if called} and not self.answered_name(node, name):
            self.ask(f"{self.label(node)}의 이름을 알려 주세요.")  # 바꿀 모델의 이름을 새 행의 이름으로 적었습니다
        likes = self.rows(node, like) if like else []
        if like and action == "ADD" and not likes:
            self.ask(f"본뜰 {self.label(node)} {named(like, '이', '가')} 이 모델에 없습니다." + self.others(node, like))
        if action != "ADD" and "ADD" not in verbs and not rows and not any(key[0] == node and key[3] == name for key in self.made):
            self.ask(self.unheld(node, name, action))  # 업무나 종류를 되물어도 고칠 행이 없습니다
        key_type = self.type(item, node, name, likes)
        if action == "ADD" and likes and self.rules.kinds[node].owner and len(likes) > 1 and not (item.get("owner") and spoken(item["owner"], self.text)):
            keys = [(node, row.owner, key_type, name) for row in likes]  # 본뜰 Flow가 여러 업무에 있으면 업무마다 하나씩입니다
        else:
            keys = [(node, self.owner(item, node, name, action, likes), key_type, name)]
        if node == "workflow" and action == "ADD" and likes:
            self.message_like(name, likes[0].name)
        for key in keys:
            self.one(item, action, key, next((row for row in likes if row.owner == key[1]), likes[0] if likes else None), verbs)

    def skipped(self, row, cells) -> None:
        """이미 그 값이라 바꾸지 않는 행을 적어 둡니다."""
        shown = f"{self.label(row.node)} {row.name}"
        labels = "·".join(self.rules.kinds[row.node].columns[column].label for column in cells)
        note = f"{named(shown, '은', '는')} 이미 {'켜져' if cells.get('enabled') == 'true' else '꺼져'} 있습니다." if cells.keys() == {"enabled"} else (
            f"{shown}의 {named(labels, '은', '는')} 이미 말씀하신 값과 같아 넣지 않았습니다.")
        entry = (f"{shown}의 {named(labels, '은', '는')} 이미 말씀하신 값과 같습니다.", note)
        self.unchanged += [entry] * (entry not in self.unchanged)

    def answered_name(self, node, name) -> bool:
        """이 종류의 이름을 되물었을 때 답한 이름인지입니다."""
        return any(f"{self.label(node)}의 이름을 알려" in reply and spoken(name, answer) for reply, answer in self.replied)

    def message_like(self, name, like) -> None:
        """본뜬 Flow의 메시지가 모델에 없으면, 본뜰 메시지와 같은 종류로 함께 더합니다."""
        if self.message_only() or self.new_messages(name) or any(self.rows(node, name) for node in self.messages):
            return
        held = [row for node in self.messages for row in self.rows(node, like)]
        if len(held) == 1:
            self.touched.append(held[0])
            self.put((held[0].node, None, None, name), "ADD", {}, held[0])

    def others(self, node, name) -> str:
        found = near(name, (row.name for row in self.context.of(node)))
        if len(found) == 1:
            return f" 이름이 비슷한 것은 {found[0]}입니다. {named(found[0], '을', '를')} 말씀하신 것이 맞는지 알려 주세요."
        return f" 이름이 비슷한 것은 {', '.join(found)}입니다. 어느 것인지 알려 주세요." if found else " 이름을 확인해 주세요."

    def unheld(self, node, name, action) -> str:
        return (f"{named(f'{self.label(node)} {name}', '은', '는')} 이 모델에 없습니다." + self.others(node, name)
                + (" 새로 만들려면 추가해 달라고 말씀해 주세요." if action == "SET" and not (self.rules.create.search(self.plain) or self.rules.more.search(self.plain)) else ""))

    def one(self, item, action, key, like, verbs) -> None:
        node, owner, kind_type, name = key
        shown = f"{self.label(node)} {name}"
        row = next((row for row in self.context.of(node) if row.key == key), None)
        made = self.made.get(key)
        if action == "SET" and row is not None and not item.get("parts") and self.added(name, item["values"]):
            action = "ADD"
        if action == "ADD" and row is not None and not like and self.within(item, node, name):
            action = "SET"  # "Report 40에도 넣어 줘"는 있는 행의 안에 더하는 것입니다
        if action == "ADD" and row is not None:
            if self.rules.kinds[node].message and any(other["kind"] == "workflow" and other["name"] == item["name"] for other in self.items):
                return  # 이미 있는 메시지를 처리할 Flow를 더하는 요청입니다
            self.touched.append(row)
            self.refuse(f"{named(shown, '은', '는')} 이미 있습니다. 내용을 바꾸려면 무엇을 바꿀지 알려 주세요.")
        if action != "ADD" and row is None and made is None:
            if action == "SET" and "ADD" in verbs:
                action = "ADD"
            else:
                self.ask(self.unheld(node, name, action))
        if action == "REMOVE":
            self.touched.append(row)
            self.put(key, "REMOVE", {}, None)
            return
        source = row if action == "SET" else like
        if source is not None:
            self.touched.append(source)
        twin = self.twin(item, row) if action == "SET" and row is not None else None
        cells = self.copied(item, row, twin) if twin else {}
        if twin:
            item = item | {"parts": [part for part in item.get("parts") or [] if self.said_part(part)]}
        if not twin or item["values"] or item["parts"]:
            cells = self.cells(item, action, key, source, cells)
        if action == "ADD":
            for column, spec in self.rules.columns(node, self.context.comm).items():
                if spec.required and like is None and (cells.get(column) is None):
                    self.ask(f"{shown}의 {named(spec.label, '을', '를')} 알려 주세요." + (f" {', '.join(spec.values)} 가운데 하나입니다." if spec.values else ""), stop=False)
            if node == "mdf" and like is None and cells.get("target") == "EQP" and not cells.get("template") and cells.get("output") != "KAFKA":
                self.ask(f"{shown}의 본문을 글자 그대로 알려 주세요.", stop=False)
            if self.missing:
                raise _Stop
        elif not cells and made is None:
            self.nothing(node, name, shown)
        elif row is not None and cells and not (self.saved and key in self.saved.keys) and all(
                row.readable(column) and (row.values[column] or None) == value for column, value in cells.items()):
            self.skipped(row, cells)
            return
        self.put(key, "SET" if action == "SET" and (made is None or made["op"] == "SET") else "ADD", cells, like)
        if action == "ADD" and like is not None and self.rules.kinds[node].message:
            self.flows_like(name, like)

    def within(self, item, node, name) -> bool:
        """ "Report 40에 넣어 줘"처럼 있는 행의 안에 더하라는 말인지입니다. "Report 40을 만들고"는 아닙니다."""
        if "parts" not in item:
            return False
        kinds, tails = self.rules.kinds[node].pattern.pattern, [self.plain[place.end():] for place in places(name, self.plain)]
        made = rf"\s*번?\s*(?:이?라는\s*)?(?:(?:{kinds}|{self.rules.message.pattern})\s*)*(?:을|를|도|은|는)?\s*(?:(?:하나|새로|신규로?|더|좀)\s*)*(?:{self.rules.create.pattern})"
        if any(re.match(made, tail, re.I) for tail in tails) or re.search(rf"(?:새|새로운|신규)\s*(?:(?:{kinds}|{self.rules.message.pattern})\s*)*{re.escape(name)}", self.plain, re.I):
            return False
        into = any(re.match(rf"\s*번?\s*(?:(?:{kinds})\s*)?(?:에다가?|에도|에는|에|의|쪽에)(?![가-힣])", tail, re.I) for tail in tails)
        inner = r"\s*번?\s*(?:(?:{0})\s*)?(?:조건|필터|필드|본문|템플릿|변수|항목|DCOP)".format(kinds)
        return any(part["edit"] == "ADD" for part in item["parts"]) and (into or any(re.match(inner, tail, re.I) for tail in tails)) or into and re.search(
            r"조건|필터|필드|본문|템플릿|DCOP", self.plain) is not None

    def added(self, name, values) -> bool:
        """있는 이름을 새로 더하라고 했는지입니다. 그 행에 무엇을 더하라는 말("Y에 설명 추가")은 아닙니다."""
        if not any(entry["column"] not in {"description", "variableId", "reportId"} for entry in values):
            return False
        for place in places(name, self.plain):
            rest = re.sub(r"^\s*[은는이가을를]?", "", self.plain[place.end():])
            verb = self.rules.create.search(rest)
            between = rest[:verb.start()] if verb else ""
            if re.search(r"(?:칸|란|항목|" + "|".join(re.escape(spec.label) for kind in self.rules.kinds.values() for spec in kind.columns.values()) + r")\s*에", between):
                continue
            if verb and not self.rules.edit.search(between) and not re.search(r"그리고|새로|[은는]\s|\.\s|\n|^\s*(?:[가-힣A-Za-z]+\s*)?(?:에|에다가?|의)\s", between):
                return True
        return False

    def put(self, key, op, cells, like) -> None:
        node, owner, kind_type, name = key
        made = self.made.setdefault(key, {
            "op": op, "node": node, "name": name, "workflowName": owner, "type": kind_type,
            "like": {"workflowName": like.owner, "type": like.type, "name": like.name} if like is not None and op == "ADD" else None, "cells": {}})
        if made["op"] != op and "REMOVE" in {op, made["op"]}:
            self.ask(f"{named(f'{self.label(node)} {name}', '을', '를')} {ACTIONS} 알려 주세요.")
        made["cells"].update(cells)

    def flows_like(self, name, like) -> None:
        """본뜬 메시지를 처리하는 Flow도 본뜹니다. 메시지만 더해 달라고 했으면 그대로 둡니다."""
        if "workflow" not in self.context.nodes or self.message_only():
            return
        for row in self.rows("workflow", like.name):
            key = ("workflow", row.owner, None, name)
            if key not in self.made and not any(held.key == key for held in self.context.rows):
                self.touched.append(row)
                self.put(key, "ADD", {}, row)

    def said_part(self, part) -> bool:
        """이름이나 값을 질문이 부른 조각인지입니다."""
        return any(spoken(text, self.asked) for text in (split_source(part["name"])[1], *(part.get("values") or [])) if text.strip() and text.strip().casefold() not in self.rules.words)

    def twin(self, item, row) -> list[Row]:
        """ "A의 조건을 B랑 같게"의 B입니다. 27B가 same_as에 적었거나, 질문이 부르지 않은 조각만 적었을 때 봅니다."""
        parts = item.get("parts") or []
        if item["same_as"]:
            return [] if item["values"] or any(map(self.said_part, parts)) and not self.rows(row.node, item["same_as"].strip()) else self.rows(row.node, spoken(item["same_as"], self.text) or item["same_as"].strip())
        if not parts or any(map(self.said_part, parts)):
            return []
        like = rf"\s*(?:(?:{self.rules.kinds[row.node].pattern.pattern}|{self.rules.message.pattern})\s*)*(?:의\s*(?:\S+\s*)?|(?:조건|필드|DCOP)\s*)?(?:(?:와|과|이?랑|하고|에)\s*(?:\S+\s*)?(?:같|똑|동일|맞[추춰])|처럼|대로)"
        found = {other.name for other in self.context.of(row.node) if other.name != row.name and any(re.match(like, self.plain[place.end():], re.I) for place in places(other.name, self.plain))}
        return self.rows(row.node, found.pop()) if len(found) == 1 else []

    def copied(self, item, row, others) -> dict:
        """다른 행과 같게 할 칸과 그 값입니다. 어느 칸인지는 그 행을 부른 문장에서 읽습니다."""
        others = [other for other in others if other.owner == row.owner] or others
        said = " ".join(line for line in re.split(r"[.!?](?=\s|$)|\n", self.plain) if any(places(other.name, line) for other in others)) or self.plain
        columns = {"model-parameter": ["value"]}.get(row.node, [])
        if row.node in LIKENED:
            words = LIKENED[row.node]
            columns = [column for column, pattern in words.items() if re.search(pattern, said, re.I)] or [
                column for column, kinds in PART_KINDS.get(row.node, {}).items() if any(part["kind"] in kinds for part in item.get("parts") or [])]
        if len(others) != 1 or not columns or not all(others[0].readable(column) for column in columns):
            self.nothing(row.node, row.name, f"{self.label(row.node)} {row.name}")
        self.touched.append(others[0])
        self.used.add(others[0].name)
        found = {column: others[0].values[column] for column in columns}
        if "actionDataIndex" in found:  # 보낼 MDF 메시지는 말하지 않았으므로 그대로 둡니다
            index = _loaded(self.current({}, row.key, row, "actionDataIndex")) or {}
            found["actionDataIndex"] = compact(index | {"fields": (_loaded(found["actionDataIndex"]) or {}).get("fields") or {}})
        return found

    def nothing(self, node, name, shown) -> None:
        """있는 행을 바꾸라고 했지만 무엇을 바꿀지 말하지 않았습니다."""
        renamed = [other for other in names_in(self.asked, self.rules) if other != name and not self.rows(node, other)
                   and re.search(rf"{re.escape(other)}\s*(?:이?라는\s*이름)?(?:으로|로)\s*(?:이름\s*)?(?:바꾸|바꿔|변경|수정|고쳐)", self.plain)]
        if self.rules.kinds[node].message and renamed:
            self.refuse(RENAME)
        columns = self.rules.columns(node, self.context.comm)
        if "value" in columns:
            self.ask(f"{shown}의 새 값을 알려 주세요.")
        if list(columns) == ["description"]:
            self.ask(f"{shown}의 새 설명을 알려 주세요.")
        self.ask(f"{shown}에서 {', '.join(column.label for column in columns.values())} 가운데 무엇을 어떻게 바꿀지 알려 주세요.")

    def cells(self, item, action, key, source: Row | None, cells: Mapping) -> dict:
        """바꿀 칸들입니다. `cells`는 다른 행과 같게 하기로 먼저 정한 칸입니다."""
        node, _, _, name = key
        columns, cells = self.rules.columns(node, self.context.comm), dict(cells)
        for entry in item["values"]:
            column, value = entry["column"], entry["value"]
            if column not in columns:
                self.unfit += [self.rules.kinds[node].columns[column].label] * (value is not None and spoken(value, self.asked) is not None)
                continue
            if column == "description" and value and spoken(value, self.asked) is None and not self.rules.describe.search(self.asked):
                continue  # 말하지 않은 설명을 붙였습니다
            words = (columns[column].values or {}).get(value)
            now = source and (source.template if column == TEMPLATE else source.values.get(column))
            if action == "SET" and value and now == value and not (words.search(self.asked) if words else spoken(value, self.asked)):
                continue  # 말하지 않은 칸의 지금 값을 함께 적었습니다
            if column == "variableId" and node == "reportides" or column == "reportId":
                # 본떠 만드는 행의 목록을 새로 말했으면 통째로 정한 것이고, "3002도"처럼 말했으면 본뜰 목록에 더하는 것입니다.
                whole = action == "ADD" and source is not None and not any(re.match(r"\s*번?\s*(?:도(?![가-힣])|까지|[을를]?\s*(?:더|추가|넣))", self.plain[place.end():])
                                                                           for token in tokens(value) for place in places(token, self.plain))
                cells[column] = self.listed(node, column, value, name, None if whole else self.current(cells, key, source, column), source and source.values[column])
            elif column == TEMPLATE:
                cells["actionDataIndex"] = self.with_template(self.value(node, column, value, name), self.current(cells, key, source, "actionDataIndex"))
            elif action == "ADD" and source is None and value is None:
                continue  # 새 행의 빈 칸은 적지 않아도 같습니다
            else:
                cells[column] = self.value(node, column, value, name)
        if node in NUMBERED and (told := next((text for part in item.get("parts") or [] if (text := self.described_as(part["name"]))), None)) and "description" in columns:
            cells.setdefault("description", told)
            item = item | {"parts": [part for part in item["parts"] if self.described_as(part["name"]) is None]}
        self.parts(item, key, source, cells, source if action == "ADD" else None)
        if node == "mdf" and action == "ADD" and source is None and "target" not in cells and (target := self.target()):
            cells["target"] = target
        return cells

    def described_as(self, text) -> str | None:
        """번호의 목록에 적은, 질문이 "설명" 바로 뒤에 말한 글입니다."""
        said = None if re.fullmatch(r"\s*\d+\s*|\*", text) else spoken(text, self.asked)
        return said if said and re.search(rf"(?:{self.rules.describe.pattern})\s*(?:은|는|을|를|에|:|=)?\s*[‘“\"'「『`]?{re.escape(said)}", self.asked, re.I) else None

    def target(self) -> str | None:
        """ "설비로 보내는"처럼 분명히 말한, MDF 메시지를 보내는 곳입니다."""
        found = [value for value, pattern in self.rules.kinds["mdf"].columns["target"].values.items()
                 if re.search(rf"(?:{pattern.pattern})\s*(?:으로|로|에|쪽|측|한테|에게)*\s*(?:보내|보낼|송신|전송|내보내)", self.plain, re.I)]
        return found[0] if len(found) == 1 else None

    def current(self, cells, key, source, column) -> str | None:
        """이번 변경까지 넣은 지금 값입니다."""
        if column in cells:
            return cells[column]
        if key in self.made and column in self.made[key]["cells"]:
            return self.made[key]["cells"][column]
        if source is None:
            return None
        if not source.readable(column) or source.values[column] and column in {"workflowFilter", "actionDataIndex", "fields", "dcopItems"} and source.json(column) is None:
            self.refuse(f"{self.label(source.node)} {source.name}의 {self.rules.kinds[source.node].columns[column].label}은 지금 값을 모두 읽지 못해 고칠 수 없습니다. TC 화면에서 바꿔 주세요.")
        return source.values[column]

    def listed(self, node, column, value, name, now, before) -> str | None:
        """Report의 변수나 Event의 Report 목록입니다. 통째로 정한 것이 아니라 더하거나 빼라고 말한 것이면 지금 목록에서 고칩니다."""
        found = tokens(value)
        if not found:
            return self.value(node, column, None, name)
        whole = found if self.same(node, column, value, name) else ()  # 다른 행의 목록을 그대로 적었습니다
        for token in found:
            if token not in {*tokens(now), *tokens(before), *whole} and spoken(token, self.asked) is None:
                rows = [row for row in self.context.of(LISTED[column]) if row.name == token]
                if rows and meant(rows[0], self.context.of(LISTED[column]), self.asked, self.rules):
                    continue
                label = self.rules.kinds[node].columns[column].label
                if rows and not spoken(token, self.denied):
                    self.ask(f"{self.label(node)} {name}에 넣을 {named(label, '이', '가')} {token}인 것이 맞는지 알려 주세요.")
                self.ask(f"{self.label(node)} {name}에 넣을 {named(label, '을', '를')} 알려 주세요.")
        verbs = [actions_of(token, self.plain, self.rules) for token in found]
        found = [token if token in {*tokens(now), *tokens(before), *whole} else self.pointed(node, column, token, name) for token in found]
        if now and not set(tokens(now)) <= set(found) and {"SET"} not in verbs:
            for token, verb in zip(found, verbs):
                now = self.item({"edit": "REMOVE" if verb == {"REMOVE"} else "ADD", "name": token}, (node, None, None, name), now, column, before)
            return now
        return separator(before, now).join(dict.fromkeys(found))

    def pointed(self, node, column, said, name) -> str:
        """목록에 새로 넣을 번호입니다. 모델이나 같은 요청에 있는 행을 가리켜야 합니다. 목록에 없는 숫자 번호는 TC가 경고하고 받으므로 그대로 둡니다."""
        listed, label = LISTED[column], self.rules.kinds[node].columns[column].label
        rows, whole = self.context.of(listed), self.context.whole(listed)
        if re.fullmatch(r"\d+", said) or any(row.name == said for row in rows) or any(
                item["kind"] == listed and item["action"] != "REMOVE" and (item["name"] or "").strip() == said for item in self.items) or not whole and NAMES.fullmatch(said):
            return said
        same = [row for row in rows if " ".join((row.values.get("description") or "").split()).casefold() == said.casefold()]
        if len({row.name for row in same}) == 1 and whole:
            self.touched += same
            self.guessed += [same[0].name] * (same[0].name not in self.guessed)
            return same[0].name
        self.ask(f"{self.label(node)} {name}에 넣을 {label}의 번호를 알려 주세요." + (f" 말씀하신 ‘{said}’에 맞는 {named(label, '은', '는')} 이 모델에 없습니다." if whole else ""))

    def with_template(self, template, now) -> str | None:
        index = _loaded(now) or {}
        index = {key: value for key, value in index.items() if key != TEMPLATE}
        if template is not None:
            index = {TEMPLATE: template} | index
        return compact(index | {"fields": index.get("fields", {})})

    # ------------------------------------------------------------ 하나씩 고치는 칸

    def repeated(self, part, key, like: Row) -> bool:
        """본뜰 행에 이미 있는 것을 그대로 옮겨 적은 조각인지입니다. 버려도 같습니다."""
        node, kind, name, source = key[0], part["kind"], part["name"].strip(), (part.get("source") or "").strip()
        if part["edit"] in {"REMOVE", "REMOVE_VALUE"} or not name:
            return False
        if kind == "condition":
            head, name = split_source(name)
            wanted = {str(value).strip().casefold() for value in part["values"]}
            leaf = next((leaf for _, leaf in leaves(like.json("workflowFilter")) if leaf.get("path") == name and head in {None, leaf.get("from")}
                         and wanted == {str(value).casefold() for value in _values(leaf)}
                         and (part["test"] in {None, leaf["comparison"]} or {part["test"], leaf["comparison"]} <= {"equals", "in"})), None)
            if leaf is None or part.get("via") and [text.replace(" ", "") for text in part["via"]] != list(leaf.get("transforms") or []):
                return False
            self.avoided(leaf["comparison"], part["values"], name)
            return True
        if kind == "dcop":
            return name in (like.json("dcopItems") or [])
        if kind == "item":
            return name in tokens(like.values[LIST_COLUMNS[node]])
        if kind == "text":
            return part["edit"] == "ADD" and not part["old"] and name in (like.values.get("template") or "")
        if node == "mdf":
            field = next((field for field in like.json("fields") or [] if field["name"] == name), None)
            return field is not None and source in {"", field["var"]} and part["required"] in {None, field["required"]}
        fields = (like.json("actionDataIndex") or {}).get("fields") or {}
        if name not in fields or part.get("via"):
            return False
        head, path = split_source(source)
        where, held = field_source(fields[name]).split(".", 1)
        return not source or path == held and head in {None, where}

    def parts(self, item, key, source, cells, like: Row | None) -> None:
        node, parts = key[0], [part for part in item.get("parts") or [] if like is None or not self.repeated(part, key, like)]
        added = []
        if node in {"mdf", "workflow"}:
            parts = self.renames(parts, key, source, cells)
        for part in parts:
            kind = part["kind"]
            if node == "workflow" and self.is_template(part, key, cells, source):
                cells["actionDataIndex"] = self.with_template(None if part["edit"] == "REMOVE" else part["name"].strip(), self.current(cells, key, source, "actionDataIndex"))
                continue
            if like is not None and kind == "condition" and part["edit"] == "ADD" and part["with"] == "AND" and self.copied_condition(part, parts, like):
                part = part | {"edit": "SET", "test": part["test"] or "equals"}
            if kind == "condition" and part["edit"] == "ADD":
                added.append(part)
            elif kind == "condition":
                cells["workflowFilter"] = self.condition(part, key, self.current(cells, key, source, "workflowFilter"))
            elif kind == "dcop":
                cells["dcopItems"] = self.link(part, key, self.current(cells, key, source, "dcopItems"))
            elif kind == "item":
                column = LIST_COLUMNS[node]
                cells[column] = self.item(part, key, self.current(cells, key, source, column), column, source and source.values[column])
            elif kind == "text":
                cells["template"] = self.body(part, key, self.current(cells, key, source, "template"))
            elif node == "mdf":
                cells["fields"] = self.mdf_field(part, key, self.current(cells, key, source, "fields"))
            else:
                cells["actionDataIndex"] = self.flow_field(part, key, self.current(cells, key, source, "actionDataIndex"))
        if added:
            cells["workflowFilter"] = self.conditions(added, key, self.current(cells, key, source, "workflowFilter"))

    def copied_condition(self, part, parts, like: Row) -> bool:
        """본뜰 Flow의 조건을 새로 적은 것인지입니다. 그 조건의 값을 바꾸는 것입니다."""
        def path(name):
            return split_source(name)[1].casefold()

        return (sum(leaf["path"].casefold() == path(part["name"]) for _, leaf in leaves(like.json("workflowFilter"))) == 1
                and sum(other["kind"] == "condition" and path(other["name"]) == path(part["name"]) for other in parts) == 1)

    def renamed(self, part, parts) -> Mapping | None:
        """ "A를 B로"처럼 필드의 이름을 바꾸라는 말을, A를 빼고 B를 더하는 것으로 적었으면 B를 더하는 조각입니다."""
        name = split_source(part["name"])[1].strip()
        return next((other for other in parts for place in places(name, self.plain) if part["kind"] == other["kind"] == "field" and other["edit"] == "ADD" and re.match(
            rf"\s*(?:필드\s*)?(?:이름\s*)?(?:을|를|은|는|에서)?\s*{re.escape(split_source(other['name'])[1].strip())}\s*(?:으로|로)(?![가-힣]*\s*읽)", self.plain[place.end():])), None)

    def renames(self, parts, key, source, cells) -> list:
        """이름만 바꾸는 필드는 그 자리에서 바꿉니다. 말하지 않은 변수, 경로와 필수 여부는 그대로 둡니다. 남은 조각을 돌려줍니다."""
        for part in [part for part in parts if part["edit"] == "REMOVE"]:
            column, old = "fields" if key[0] == "mdf" else "actionDataIndex", part["name"].strip()
            if (new := self.renamed(part, parts)) is None:
                continue
            now, name = _loaded(self.current(cells, key, source, column)), spoken(new["name"].strip(), self.asked)
            held = [field["name"] for field in now or []] if key[0] == "mdf" else list((now or {}).get("fields") or {})
            if old not in held or name in held:
                continue
            if key[0] == "mdf":
                cells[column] = compact([field | {"name": name} if field["name"] == old else field for field in now])
            else:
                cells[column] = compact(now | {"fields": {name if field == old else field: value for field, value in now["fields"].items()}})
            field = next((field for field in now if field["name"] == old), {}) if key[0] == "mdf" else {}
            more = new.get("source") and new["source"].strip() not in {name, field.get("var")} or new.get("via") or new.get("required") not in {None, field.get("required")}
            parts = [new | {"edit": "SET"} if other is new else other for other in parts if other is not part and (more or other is not new)]
        return parts

    def is_template(self, part, key, cells, source) -> bool:
        """DCOP 연결이나 필드로 적었지만 그 Flow가 보내는 MDF 메시지를 부른 것인지입니다."""
        name = part["name"].strip()
        if part["kind"] not in {"dcop", "field"} or part["edit"] == "SET" or spoken(name, self.asked) is None or any(row.name == name for row in self.context.of("dcop-itemes")):
            return False
        index = _loaded(self.current(cells, key, source, "actionDataIndex")) or {}
        if name in (index.get("fields") or {}) or part["kind"] == "field" and part["edit"] == "ADD":
            return False
        return index.get(TEMPLATE) == name if part["edit"] == "REMOVE" else any(row.name == name for row in self.context.of("mdf"))

    def unworked(self, held) -> list | None:
        """ "trim 처리만 없애고"처럼 값을 다듬지 말라고 했을 때 남길 다듬는 방법입니다. 그런 말이 없거나 다듬고 있지 않으면 None입니다."""
        said = [found.group() for found in _UNWORKED.finditer(self.plain)] if held else []
        if not said:
            return None
        name = [str(one if isinstance(one, str) else one.get("name")).split("(")[0] for one in held]
        called = [one for one, known in zip(held, name) if known in self.rules.transforms and any(self.rules.transforms[known].search(text) for text in said)]
        return [one for one in held if one not in called] if called else []

    def place(self, path, column) -> tuple[str, str]:
        """경로가 어디(data, metadata)의 무엇인지입니다."""
        head, rest = split_source(path)
        said = spoken(path.strip(), self.asked) or spoken(rest, self.asked)
        known = found if (found := _spelled(split_source(said)[1] if said else rest, self.sources)) in self.sources else None
        # 어디서 읽을지(metadata)만 있고 무엇을 읽을지가 없는 조건도 되묻습니다.
        if known is None and (not said or "=" in said or head is None and rest.casefold() in SOURCES and column == "조건"):
            self.ask(f"{column}에 쓸 경로를 글자 그대로 알려 주세요.")
        rest = known or split_source(said)[1]
        spelled = split_source(said)[0] if said else None
        if spelled or head and re.search(rf"(?<![A-Za-z]){head}(?![A-Za-z])" + (r"|메타\s*데이터" if head == "metadata" else ""), self.asked, re.I):
            return spelled or head, rest
        found = self.sources.get(rest, {})
        near = re.search(rf"(?:metadata|메타\s*데이터)\s*(?:에서|의|에)\s*(?:있는\s*)?{re.escape(rest)}(?![A-Za-z0-9_])", self.asked, re.I)
        return "metadata" if near else next(iter(found)) if len(found) == 1 else "data", rest

    def transforms(self, part) -> list[str]:
        found = []
        for text in part.get("via") or []:
            shape = re.fullmatch(r"\s*([A-Za-z]+)\s*(?:\(\s*(\d*)\s*\))?\s*", text)
            if shape is None or shape[1].casefold() not in self.rules.transforms or shape[2] and spoken(shape[2], self.asked) is None:
                self.ask("값을 어떻게 다듬어 비교하거나 옮길지 알려 주세요. 예를 들면 앞뒤 공백 제거, 대문자로 바꾸기, 앞 4글자입니다.")
            found.append(shape[1].casefold() + (f"({shape[2]})" if shape[2] else ""))
        return found

    def expected(self, values, test, path, source, now: Iterable = ()):
        """비교할 값입니다."""
        found, used = [], [value for held in self.sources.get(path, {}).values() for expected in held for value in _values({"expected": expected})]
        for value in values:
            value = value.strip()
            if (unit := unit_in(self.asked, told=True)) and (turned := in_unit(value, self.asked, unit)):
                value = turned[0]  # "초로 올라오는 값"이라고 했으므로 2분은 120입니다
                found.append(expected_value(value, test, self.sources.get(path, {}).get(source, [])))
                continue
            said = spoken(value, self.asked) if value and value not in SECRET_VALUES else None
            if said != value and (kept := next((held for held in (*now, *(used if said is None and value not in SECRET_VALUES else ())) if same_value(value, held)), None)) is not None:
                found.append(kept)  # 지금 모델의 같은 경로에 있는 값은 그 표기를 그대로 둡니다
                continue
            if said is None or test in SIZES and not re.fullmatch(r"-?[\d,.]+", said):
                self.ask(f"{path} 조건의 값을 글자 그대로 알려 주세요.")
            text = said.replace(",", "") if re.fullmatch(r"\d{1,3}(?:,\d{3})+", said) else said
            found.append(expected_value(text, test, self.sources.get(path, {}).get(source, [])))
        if not found:
            self.ask(f"{path} 조건의 값을 알려 주세요.")
        if test == "in":
            return found
        if len(found) > 1:
            self.ask(f"{path} 조건의 값이 {', '.join(map(str, found))} 가운데 무엇인지 알려 주세요.")
        return found[0]

    def avoided(self, test, values, path) -> None:
        """ "DUMMY면 안 타게"를 DUMMY일 때만 도는 조건으로 적었으면 되묻습니다. "DUMMY가 아니면 안 타게"는 맞게 적은 것입니다."""
        if test in {"equals", "in", "contains"} and any(self.rules.skip.match(self.plain, spots[-1].end()) for value in values if (spots := places(value, self.plain))):
            shown = "·".join(values)
            self.ask(f"{named(path, '이', '가')} {shown}일 때만 돌게 할지, {named(shown, '이', '가')} 아닐 때 돌게 할지 알려 주세요.")

    def conditions(self, parts, key, now) -> str:
        root, added, joins = _loaded(now), [], []
        # "A나 B면 안 돌게"는 A도 아니고 B도 아닐 때 도는 것입니다.
        parts = [part | {"values": [value], "with": "AND"} for part in parts for value in part["values"]] if any(
            part["test"] == "not_equals" and len(part["values"]) > 1 for part in parts) and all(part["test"] == "not_equals" and part["values"] for part in parts) else parts
        for part in parts:
            source, path = self.place(part["name"], "조건")
            test, values = part["test"] or "equals", part["values"]
            test = "equals" if test == "in" and len(values) == 1 else "in" if test == "equals" and len(values) > 1 else test
            self.avoided(test, values, path)
            leaf = {"from": source, "path": path, "comparison": test, "expected": self.expected(values, test, path, source)}
            leaf |= {"transforms": via} if (via := self.transforms(part)) else {}
            held = [other for _, other in leaves(root)]
            if leaf in held:
                self.refuse(f"{self.label(key[0])} {key[3]}에 {condition_text(leaf)} 조건이 이미 있습니다.")
            joins.append("or" if part["with"] == "OR" else "and")
            if joins[-1] == "and" and any(_overlapping(leaf, other) for other in held):
                self.ask(f"{key[3]} Flow에 {path} 조건이 이미 있습니다. 지금 조건을 바꿀지, 조건을 하나 더 넣을지 알려 주세요. 지금 조건은 {filter_text(root)}입니다.")
            added.append(leaf)
        among = set(joins[1:]) or {"and"}
        if len(among) > 1:
            self.ask("조건들을 어떻게 묶을지 알려 주세요. 모두 만족해야 하는지, 하나만 만족해도 되는지입니다.")
        if root is None and joins[0] == "or" and len(added) > 1:
            among = {"or"}
        return compact(with_conditions(root, added, among.pop(), joins[0]))

    def leaf(self, part, key, root) -> tuple[tuple, dict]:
        """고치거나 뺄 조건 하나입니다. 둘 이상으로 읽히면 되묻습니다."""
        head, path = split_source(part["name"])
        held = [(trail, leaf) for trail, leaf in leaves(root) if str(leaf.get("path")).casefold() == path.casefold() and head in {None, leaf.get("from")}]
        if not held:
            self.ask(f"{self.label(key[0])} {key[3]}에 {path if spoken(path, self.asked) else '말씀하신'} 조건이 없습니다." + (f" 지금 조건은 {filter_text(root)}입니다." if root else " 지금은 조건이 없습니다."))
        for wanted in ([part["old"]] if part["old"] else []), (part["values"] if part["edit"] in {"REMOVE", "REMOVE_VALUE"} else []):
            narrowed = [(trail, leaf) for trail, leaf in held if any(same_value(value, one) for value in _values(leaf) for one in wanted)]
            if wanted and len(held) > 1 and narrowed:
                held = narrowed
        if len(held) > 1:
            self.ask(f"{key[3]} Flow에 {path} 조건이 {len(held)}개 있습니다({', '.join(condition_text(leaf) for _, leaf in held)}). 어느 것인지 알려 주세요.")
        return held[0]

    def condition(self, part, key, now) -> str | None:
        root, edit = _loaded(now), part["edit"]
        if edit == "REMOVE" and part["name"].strip() == "*":
            if root is None:
                self.refuse(f"{self.label(key[0])} {key[3]}에는 지금 조건이 없습니다.")
            return None
        trail, leaf = self.leaf(part, key, root)
        path, source, now_values = leaf["path"], leaf["from"], _values(leaf)
        if edit == "REMOVE":
            if len(now_values) > len(part["values"]) > 0 and leaf["comparison"] == "in":
                edit = "REMOVE_VALUE"  # 목록에서 값 하나를 빼라는 말입니다
            else:
                left = without_leaves(root, [trail])
                return compact(left) if left else None
        changed = deepcopy(leaf)
        if edit == "ADD_VALUE":
            self.avoided("in", part["values"], path)
            if leaf["comparison"] not in {"in", "equals"}:
                self.ask(f"{path} 조건은 {condition_text(leaf)}입니다. 어떻게 바꿀지 알려 주세요.")
            new = self.expected(part["values"], "in", path, source)
            if any(same_value(value, held) for value in new for held in now_values):
                self.refuse(f"{key[3]} Flow의 {path} 조건에 {', '.join(map(str, new))} 값이 이미 있습니다.")
            changed |= {"comparison": "in", "expected": [*now_values, *new]}
        elif edit == "REMOVE_VALUE":
            gone = self.expected(part["values"], "in", path, source, now_values)
            if not all(any(same_value(value, held) for held in now_values) for value in gone):
                self.refuse(f"{key[3]} Flow의 {path} 조건에 {', '.join(map(str, gone))} 값이 없습니다.")
            left = [value for value in now_values if not any(same_value(value, one) for one in gone)]
            if not left:
                left_root = without_leaves(root, [trail])
                return compact(left_root) if left_root else None
            changed["expected"] = left if leaf["comparison"] == "in" else left[0]
        else:
            values, wanted = part["values"], part["test"]
            if wanted == "in" and len(values) == 1 and leaf["comparison"] != "in":
                wanted = "equals"
            kept = self.unworked(leaf.get("transforms"))
            if (values and kept is None and not part.get("via") and wanted in {None, leaf["comparison"]} and len(values) == len(now_values)
                    and all(any(same_value(value, held) for held in now_values) for value in values)):
                if len(self.items) == 1 and len(self.items[0]["parts"]) == 1 and not any(spoken(value, self.asked) for value in values):
                    self.ask(f"{key[3]} Flow의 {path} 조건을 어떤 값으로 바꿀지 알려 주세요. 지금은 {condition_text(leaf)}입니다.")
                return now  # 그대로인 조건을 함께 적었습니다
            test = wanted or leaf["comparison"]
            if part["old"] and part["test"] != "in":
                values = [value for value in values if not same_value(value, part["old"])] or values
            if values and test == "equals" and len(values) > 1:
                test = "in"
            if values and leaf["comparison"] == "in" and part["test"] in {None, "in"} and part["old"] and len(now_values) > 1 and any(same_value(part["old"], held) for held in now_values):
                new = self.expected(values, "in", path, source, now_values)  # 목록의 값 하나를 다른 값으로 바꾸는 말입니다
                if len(values) == 1:
                    changed["expected"] = [new[0] if same_value(value, part["old"]) else value for value in now_values]
                else:
                    changed["expected"] = new
            elif values:
                if test == "in" and len(values) == 1 and part["test"] is None:
                    test = "equals"
                changed |= {"comparison": test, "expected": self.expected(values, test, path, source, now_values if test == "in" else ())}
            elif test != leaf["comparison"]:
                changed["comparison"] = test
                changed["expected"] = [*now_values] if test == "in" else expected_value(str(now_values[0]), test, [now_values[0]])
            elif not part.get("via") and kept is None:
                self.ask(f"{path} 조건을 어떻게 바꿀지 알려 주세요. 지금은 {condition_text(leaf)}입니다.")
            if kept is not None:
                changed = {name: value for name, value in changed.items() if name != "transforms"} | ({"transforms": kept} if kept else {})
            elif via := self.transforms(part):
                changed["transforms"] = via
            self.avoided(changed["comparison"], values, path)
        return compact(with_leaf(root, trail, changed))

    def link(self, part, key, now) -> str | None:
        """Flow와 DCOP 항목의 연결입니다."""
        linked, shown = _loaded(now) or [], f"{self.label(key[0])} {key[3]}"
        if part["name"].strip() == "*" and part["edit"] == "REMOVE":
            return None
        name = self.known(part, linked if part["edit"] == "REMOVE" else [row.name for row in self.context.of("dcop-itemes")] + linked, "DCOP 항목", key, self.context.of("dcop-itemes"))
        if part["edit"] == "ADD":
            if name in linked:
                self.refuse(f"{shown}에 DCOP 항목 {named(name, '이', '가')} 이미 연결되어 있습니다.")
            return compact(sorted([*linked, name]))
        if name not in linked:
            self.refuse(f"{shown}에 DCOP 항목 {named(name, '이', '가')} 연결되어 있지 않습니다.")
        left = [other for other in linked if other != name]
        return compact(left) if left else None

    def known(self, part, names, label, key, rows=()) -> str:
        """조각의 이름입니다. 고치거나 뺄 것은 그 행에 있으면 받고, 새로 넣을 것은 질문이 불러야 합니다. `rows`는 넣을 수 있는 행들이고, 27B가 그 하나를 골랐으면 그 짐작을 보입니다."""
        name, shown = part["name"].strip(), f"{self.label(key[0])} {key[3]}"
        held, said = _spelled(name, names), spoken(name, self.asked)
        if held in names and part["edit"] != "ADD":
            return held
        if said is not None:
            return _spelled(said, names)
        row = next((row for row in rows if row.name == name), None) if part["edit"] == "ADD" else None
        if row is not None and meant(row, list(rows), self.asked, self.rules):
            return held
        if (held in names or row is not None) and not spoken(held, self.denied):
            self.ask(f"{shown}에서 {label} {named(held, '을', '를')} 말씀하신 것이 맞는지 알려 주세요.")
        verb = {"ADD": "에 넣을", "REMOVE": "에서 뺄"}.get(part["edit"], "에서 바꿀")
        self.ask(f"{shown}{verb} {label}의 이름을 알려 주세요.")

    def item(self, part, key, now, column, before) -> str | None:
        """Report의 변수나 Event의 Report를 하나 더하거나 뺍니다. 구분 글자는 이번 변경 전의 목록(`before`)을 따릅니다."""
        label, shown = self.rules.kinds[key[0]].columns[column].label, f"{self.label(key[0])} {key[3]}"
        compared = [row.name for row in self.context.of(key[0]) if part["name"].strip() in tokens(row.values.get(column)) and self.liked(row.name)] if part["edit"] == "ADD" else []
        self.used |= set(compared)
        name = part["name"].strip() if compared else self.known(part, tokens(now), label, key, self.context.of(LISTED[column]))
        if part["edit"] == "ADD":
            name = name if compared or name in tokens(now) else self.pointed(key[0], column, name, key[3])
            if name in tokens(now):
                self.refuse(f"{shown}에 {label} {named(name, '이', '가')} 이미 있습니다.")
            return with_token(now, name, separator(before, now))
        if name not in tokens(now):
            self.refuse(f"{shown}에 {label} {named(name, '이', '가')} 없습니다.")
        return without_token(now, name)

    def flow_field(self, part, key, now) -> str:
        index = _loaded(now) or {}
        fields, shown = dict(index.get("fields") or {}), f"{self.label(key[0])} {key[3]}"
        if part["edit"] == "REMOVE" and part["name"].strip() == "*":
            return compact(index | {"fields": {}})
        name = self.known(part, list(fields), "필드", key)
        if part["edit"] == "REMOVE":
            if name not in fields:
                self.refuse(f"{shown}에 {name} 필드가 없습니다.")
            del fields[name]
            return compact(index | {"fields": fields})
        if part["edit"] == "ADD" and name in fields:
            self.refuse(f"{shown}에 {name} 필드가 이미 있습니다.")
        if part["edit"] == "SET" and name not in fields and (verbs := actions_of(name, self.plain, self.rules)) and "ADD" not in verbs:
            self.ask(f"{shown}에 {name} 필드가 없습니다. {_now_fields(fields)}")
        held = fields.get(name)
        kept = self.unworked(held.get("transforms")) if isinstance(held, dict) else None
        if part["edit"] == "SET" and not part["source"] and not part.get("via") and kept is None:
            self.ask(f"{shown}의 {name} 필드에 넣을 값의 경로를 알려 주세요.")
        given = (part["source"] or "").strip()
        place = _only_place(given, name)
        if place and held is not None and split_source(field_source(held))[1] != name:
            self.ask(f"{shown}의 {name} 필드에 넣을 값의 경로를 글자 그대로 알려 주세요. 지금은 {field_source(held)}입니다.")
        if place:
            given = f"{place}.{name}"  # 어디서 읽을지만 말했으므로 읽을 이름은 필드 이름입니다
        elif held is not None and given:
            where, now_path = field_source(held).split(".", 1)
            head, path = split_source(given)
            if path == now_path and head in {None, where} or self.only_name(path, name):
                if not part.get("via") and kept is None and not self.apart(path, name):
                    self.ask(f"{shown}의 {name} 필드에 넣을 값의 경로를 알려 주세요.")
                given = ""  # 다듬는 방법만 말했으므로 경로는 그대로 둡니다
        # 다른 Flow의 같은 필드가 읽는 경로는 말하지 않아도 받습니다.
        used = {split_source(field_source(value))[1] for row in self.context.of("workflow") for field, value in ((row.json("actionDataIndex") or {}).get("fields") or {}).items() if field == name}
        if given and split_source(given)[1].casefold() != name.casefold() and split_source(given)[1] not in used and not self.apart(split_source(given)[1], name):
            self.ask(f"{shown}의 {name} 필드에 넣을 값의 경로를 글자 그대로 알려 주세요.")
        if given or held is None:
            source, path = self.place(given or name, f"{name} 필드")
        else:
            source, path = (held.get("from", "data"), held["path"]) if isinstance(held, dict) else ("data", held)
        transforms = kept if kept is not None else self.transforms(part) or (list(held.get("transforms") or []) if isinstance(held, dict) else [])
        value = field_value(source, path, transforms)
        # 지금 있는 필드의 모양은 바꾸지 않습니다.
        fields[name] = {"from": source, "path": path} | ({"transforms": transforms} if transforms else {}) if isinstance(held, dict) else value
        return compact(index | {"fields": fields})

    def mdf_field(self, part, key, now) -> str | None:
        fields, shown = list(_loaded(now) or []), f"{self.label(key[0])} {key[3]}"
        name = self.known(part, [field["name"] for field in fields], "필드", key)
        held = next((field for field in fields if field["name"] == name), None)
        if part["edit"] == "REMOVE":
            if held is None:
                self.refuse(f"{shown}에 {name} 필드가 없습니다.")
            left = [field for field in fields if field is not held]
            return compact(left) if left else None
        if part["edit"] == "ADD" and held is not None:
            self.refuse(f"{shown}에 {name} 필드가 이미 있습니다.")
        if held is None and part["edit"] == "SET" and (verbs := actions_of(name, self.plain, self.rules)) and "ADD" not in verbs:
            self.ask(f"{shown}에 {name} 필드가 없습니다. {_now_fields(field['name'] for field in fields)}")
        required = part["required"]
        given = (part["source"] or "").strip()
        given = "" if _only_place(given, name) else given
        if held is not None and given == held["var"]:
            variable = given if self.apart(given, name) else None  # 바꾸지 않은 변수를 함께 적었습니다
        else:
            variable = self.variable(given, name) if given and not self.only_name(given, name) else None
        if held is None:
            made = {"name": name, "var": variable or self.default_variable(name), "required": True if required is None else required}
            return compact([*fields, made])
        changed = held | ({"var": variable} if variable else {}) | ({"required": required} if required is not None else {})
        if changed == held and (len(self.items) == 1 and len(self.items[0]["parts"]) == 1 or required is None):  # "전부 필수로"에는 이미 필수인 필드도 있습니다
            self.ask(f"{shown}의 {name} 필드에서 무엇을 바꿀지 알려 주세요.")
        return compact([changed if field is held else field for field in fields])

    def only_name(self, value, name) -> bool:
        """필드 이름과 대소문자만 다른 값인데, 질문에는 필드의 이름으로만 나왔는지입니다."""
        return value.casefold() == name.casefold() and spoken(value, self.asked) is not None and not self.apart(value, name)

    def apart(self, value, name) -> bool:
        """값을 필드의 이름과 따로 말했는지입니다. "LOTNO 필드를 필수로"의 LOTNO는 값을 말한 것이 아닙니다."""
        if value.casefold() != name.casefold():
            return spoken(value, self.asked) is not None
        return any(re.match(r"\s*(?:이?라는\s*)?(?:변수|값|경로)?\s*(?:(?:으로|로|에서)(?![가-힣])|[을를]\s*읽)", self.asked[place.end():])
                   or re.search(r"(?:변수|값|경로|source|data|metadata|param)\S{0,2}\s*(?:이름\S?\s*)?[.:=]?\s*$", self.asked[:place.start()], re.I) for place in places(value, self.asked))

    def variable(self, source, name) -> str:
        said = spoken(source.strip(), self.asked)
        if said is None and source in self.variables(name):
            return source
        if said is None or "=" in said:
            self.ask("필드에 넣을 값의 이름(변수)을 글자 그대로 알려 주세요.")
        return said

    def default_variable(self, name) -> str:
        """값의 이름을 말하지 않은 필드입니다. 같은 이름의 필드가 지금 모델에서 한 가지 값만 쓰면 그것이고, 아니면 필드 이름입니다."""
        used = self.variables(name)
        return used.pop() if len(used) == 1 else name

    def variables(self, name) -> set[str]:
        """지금 모델에서 그 이름의 필드가 쓰는 값의 이름들입니다."""
        return {field["var"] for row in self.context.of("mdf") for field in row.json("fields") or [] if field.get("name") == name}

    def body(self, part, key, now) -> str | None:
        shown = f"{self.label(key[0])} {key[3]}의 본문"
        text = spoken_block(part["name"], self.asked)
        if text is None:
            self.ask(f"{shown}에서 고칠 글을 글자 그대로 알려 주세요.")
        old = part["old"]
        if part["edit"] == "ADD":
            made = with_text(now, text, old)
        elif part["edit"] == "REMOVE":
            made = without_text(now or "", text)
        else:
            made = now.replace(old, text) if old and now and now.count(old) == 1 else None
        if made is None:
            self.ask(f"{shown}에서 고칠 곳을 정하지 못했습니다. 본문 전체를 새로 적어 주세요.")
        return made


RENAME = "이름은 바꿀 수 없습니다. 지금 행을 지우고 새 이름으로 추가해 달라고 요청해 주세요."


def _spelled(said: str, names: Iterable[str]) -> str:
    """지금 모델에 적힌 표기입니다. 그런 이름이 없거나 대소문자만 다른 것이 여럿이면 말한 그대로입니다."""
    names = set(names)
    same = {name for name in names if name.casefold() == said.casefold()}
    return said if said in names or len(same) != 1 else same.pop()


def _only_place(source: str, name: str) -> str | None:
    """경로가 어디서 읽을지(data, metadata, param)만 말한 것이면 그곳입니다. 그 낱말이 필드의 이름이면 아닙니다."""
    place = "metadata" if re.fullmatch(r"메타\s*데이터", source) else source.casefold()
    return place if place in SOURCES and source.casefold() != name.casefold() else None


def _now_fields(names: Iterable[str]) -> str:
    names = ", ".join(names)
    return f"지금 필드는 {names}입니다." if names else "지금은 필드가 없습니다."


def _loaded(text: str | None):
    return json.loads(text) if text else None


def _overlapping(leaf, held) -> bool:
    """같은 경로를 같은 쪽으로 견주어, 더하는 것이 아니라 바꾸라는 말일 수 있는 조건들인지입니다. "0 초과"와 "25 이하"는 함께 둘 수 있습니다."""
    side = {"greater_than": "greater", "greater_than_or_equal": "greater", "less_than": "less", "less_than_or_equal": "less", "in": "equals"}
    return all(leaf[key] == held.get(key) for key in ("from", "path")) and side.get(leaf["comparison"], leaf["comparison"]) == side.get(held["comparison"], held["comparison"])


def _values(leaf) -> list:
    expected = leaf.get("expected")
    return list(expected) if isinstance(expected, list) else [expected]


def check(output: Mapping, context: ModelContext, change: Mapping, rules: ModelChangeRules) -> tuple[Checked, list[Row]]:
    """TC에 보낼 변경과 되물을 말입니다. 함께 쓴 행은 답의 근거 범위에 씁니다."""
    checker = _Check(context, change, rules, [item for item in output["changes"] if item["kind"] != OUTSIDE and item["kind"] in context.nodes])
    if not any(pattern.search(checker.plain) for pattern in rules.transforms.values()):  # 다듬으라는 말이 없는데 채운 방법입니다
        checker.items = [item | {"parts": [part | {"via": []} if part.get("via") else part for part in item["parts"]]} if item.get("parts") else item for item in checker.items]
    outside, absent, unplaced = [], checker.absent, []
    for item in output["changes"]:
        if item["kind"] == OUTSIDE:
            words = (item["name"] or "").split()
            outside.append(next((said for size in range(len(words), 0, -1) if (said := spoken(" ".join(words[:size]), checker.text))), ""))
        elif item["kind"] not in context.nodes:
            absent.append(rules.kinds[item["kind"]].label)
    for item in checker.items:
        try:
            checker.each(item)
        except _Stop:
            pass
    checker.context, checker.kept = context, checker.kept - checker.made.keys()
    if _renumbered(checker, refused_before(change)):
        return Checked(refused=(RENAME,)), []
    if checker.unchanged and not checker.made and not checker.missing:
        checker.refused += [line for line, _ in checker.unchanged]
    _with_messages(checker)
    spare = made_name(change)
    if not output["changes"] and not spare:
        # 이 모델에 없는 종류만 말했으면 무엇을 바꿀지 되물을 것이 없습니다.
        said, gone = asked_kinds(context, checker.asked, rules)
        absent = [] if said else [rules.kinds[node].label for node in gone]
    if checker.items and not checker.missing and not checker.refused:
        unplaced = _unplaced(checker, change)
        wide = checker.every() and (unplaced or checker.guessed and any(len(context.of(item["kind"])) > MAX_CHANGES for item in checker.items))
        if len(output["changes"]) == MAX_CHANGES and (wide or any(len(names) > MAX_CHANGES for names in checker.spans)):
            return Checked(several=True), []
        _filled(checker)
    if not (checker.made or checker.missing or checker.refused or outside or absent or spare or checker.saved):
        checker.ask("무엇을 어떻게 바꿀지 이름과 새 값을 함께 알려 주세요.", stop=False)
    if outside and change.get("chosen") and not checker.items and not absent:
        # 모델에 있는 행이나 종류를 불렀는데 모델의 것이 아니라고 읽었습니다.
        rows, kinds = asked_rows(context, checker.asked), asked_kinds(context, checker.asked, rules)[0]
        if rows or kinds:
            outside = []
            checker.ask(f"{checker.label(rows[0].node)} {rows[0].name}에서 무엇을 어떤 값으로 바꿀지 알려 주세요." if rows
                        else f"{'·'.join(map(checker.label, kinds))} 가운데 어느 것의 무엇을 어떤 값으로 바꿀지 이름을 함께 알려 주세요.", stop=False)
    made = tuple(unsaved(checker.made.values(), checker.saved, context) if checker.saved else checker.made.values())
    if checker.saved:
        keys = {key_of(item) for item in made}
        checker.touched += [row for row in context.rows if row.key in keys]  # 카드에 지금 값을 보이는 행입니다
    if len(made) > MAX_CHANGES:
        return Checked(several=True), []
    notes = [note for _, note in checker.unchanged] if made else []
    if checker.kept and not checker.missing and not checker.refused:
        notes.append(f"앞 변경안에서 이미 저장한 {named(', '.join(f'{checker.label(key[0])} {key[3]}' for key in sorted(checker.kept, key=str)), '은', '는')} 그대로 둡니다.")
    if checker.unfit:
        notes.append(f"{named('·'.join(dict.fromkeys(checker.unfit)), '은', '는')} {context.comm} 모델에 없는 칸이라 넣지 않았습니다.")
    if made and checker.guessed:
        notes.append(f"이름을 말씀하지 않아 {', '.join(checker.guessed)}{'으로' if checker.guessed[-1][-1] in '036MNmn' else '로'} 읽었습니다.")
    if made and not checker.missing and unplaced:
        notes.append(f"{named(', '.join(unplaced), '은', '는')} 이 변경안에 넣지 않았습니다.")
    return Checked(made, tuple(checker.missing), tuple(checker.refused), tuple(dict.fromkeys(absent)), tuple(dict.fromkeys(outside)), saved=checker.saved is not None, kept=checker.kept, notes=tuple(notes)), checker.touched


def _with_messages(checker: _Check) -> None:
    """새 Flow의 메시지가 모델에 없으면 TC가 거절하므로, 메시지도 함께 더할지 묻습니다. 그렇다고 답했으면 함께 더합니다."""
    context, rules = checker.context, checker.rules
    if checker.missing or checker.refused or not checker.messages or not all(map(context.whole, checker.messages)):
        return
    held = {row.name for node in checker.messages for row in context.of(node)} | {change["name"] for change in checker.made.values() if change["node"] in checker.messages}
    for name in dict.fromkeys(change["name"] for change in checker.made.values() if change["node"] == "workflow" and change["op"] == "ADD"):
        if name in held:
            continue
        node = next((node for node in checker.messages if rules.kinds[node].names and rules.kinds[node].names.fullmatch(name)), checker.messages[0])
        shown = f"{rules.kinds[node].label} {name}"
        if f"{shown}도 함께 추가" in checker.agreed:
            checker.put((node, None, None, name), "ADD", {}, None)
        else:
            checker.ask(f"Flow {named(name, '이', '가')} 처리할 메시지가 이 모델에 없습니다. {shown}도 함께 추가하는 것이 맞는지 알려 주세요.", stop=False)


def _renumbered(checker: _Check, told: bool) -> bool:
    """이름이나 번호를 바꾸라는 말인지입니다. TC는 행의 이름을 바꾸지 못하므로 27B가 어떻게 적었든 안내합니다. 이미 안내한 뒤에는 마지막 말만 봅니다."""
    plain, rules = with_called(checker.last) if told else checker.plain, checker.rules
    edit = r"\s*번?\s*(?:으로|로)\s*(?:(?:좀|다시|새로)\s*)*(?:바꾸|바꿔|바꿀|변경|교체|수정|고쳐|고치)"
    kinds = {item["kind"] for item in checker.items}
    for node in kinds:
        if node not in NUMBERED and not rules.kinds[node].message:
            continue
        held = {row.name for row in checker.context.of(node)}
        kind = rf"(?:{rules.kinds[node].pattern.pattern}|{rules.message.pattern})" if rules.kinds[node].message else rf"(?:{rules.kinds[node].pattern.pattern})"
        named_so = re.search(rf"{kind}\s*(?:의\s*)?(?:번호|ID|이름|명칭)\s*(?:을|를|도|만)?\s*({NAMES.pattern}){edit}", plain, re.I)
        found = [named_so] if named_so and kinds <= {node} else []
        found += [match for name in held for match in re.finditer(
            rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*번?\s*(?:{kind}\s*)*(?:을|를|에서)\s*({NAMES.pattern}){edit}", plain, re.I)]
        if any(match[match.lastindex] not in held and not any(match[match.lastindex] == row.name for row in checker.context.rows) for match in found):
            return True
    return False


def _targets(checker: _Check, change: Mapping) -> set[str]:
    """요청이 부른 모델과 설비의 이름입니다."""
    from .model_change import find_target

    return {name.casefold() for name in (checker.model, checker.context.name, checker.context.parent, *change["several"], *strings(change.get("new") or {}),
                                         *(found for text in change["questions"] for target in [find_target(text, checker.rules)] for found in (target.name, *target.several))) if name}


def _unplaced(checker: _Check, change: Mapping) -> list[str]:
    """요청이 불렀지만 변경에 들어가지 않은 이름과 번호입니다. 되묻지 않고 답에 알리므로, 27B가 빠뜨린 변경이 있으면 사용자가 봅니다."""
    rules, context, plain = checker.rules, checker.context, checker.plain
    rows = {row.name.casefold() for row in context.rows}
    known = _targets(checker, change) | {name.casefold() for name in (*checker.used, *(key[3] for key in checker.kept))}
    # 업무, 그룹, 경로와 지금 값은 바꿀 것의 이름이 아닙니다. 바꾸지 않는 Flow의 action은 그 Flow를 부른 이름일 수 있습니다.
    touched = {row.key for row in checker.touched}
    actions = {row.values["actionName"].casefold() for row in context.rows if row.values.get("actionName") and row.key not in touched}
    inner = {text.casefold() for row in context.rows for text in (row.owner, *_held(row)) if text and text.casefold() not in actions} | {name.casefold() for name in (*checker.sources, *checker.fields)}
    texts = [text for text in strings([checker.items, list(checker.made.values())])]
    texts += [text.replace(",", ", ") for text in texts if "," in text]
    replaced, latest = _replaced(checker), names_in(checker.last, rules) if "\n" in checker.asked else ()

    def skipped(name):
        low = name.casefold()
        path = split_source(name)[1].casefold()
        # 앞에서 잘못 적었다가 마지막 말에서 바로잡은 이름은 알릴 것이 아닙니다.
        corrected = low not in rows and not spoken(name, checker.last) and any(likeness(name, other) >= ALIKE for other in latest)
        spots = places(name, plain)
        value = bool(spots) and all(re.match(r"\s*(?:으로|로|이?라고)요?(?![가-힣])", plain[place.end():]) for place in spots)  # "MANUAL로 바꿔"의 MANUAL은 이름이 아닙니다
        if low in known or checker.liked(name) or any(spoken(name, text) for text in texts) or low not in rows and (low in inner or path in inner or value) or corrected:
            return True
        return low in replaced and actions_of(name, plain, rules) != {"REMOVE"}

    numbers = [number for number in re.findall(r"(?<![A-Za-z0-9_.,])\d+(?![A-Za-z0-9_.])", plain) if any(row.name == number for node in NUMBERED if node in context.nodes for row in context.of(node))]
    return [name for name in dict.fromkeys([*names_in(checker.asked, rules), *numbers]) if not skipped(name)]


def _held(row: Row) -> Iterable[str]:
    """행의 칸에 든 값들입니다."""
    for column, text in row.values.items():
        if text and column != "description":
            yield from strings(json.loads(text)) if column in {"workflowFilter", "actionDataIndex", "dcopItems", "fields"} and row.json(column) is not None else (text, *tokens(text))


def _filled(checker: _Check) -> None:
    """새 행 하나를 더할 때, 요청이 말했지만 27B가 빠뜨린 고르는 칸을 채웁니다."""
    change = next(iter(checker.made.values()), None)
    if change is None or change["op"] != "ADD" or change["like"] or len(checker.made) > 1:
        return
    columns = {column: spec.values for column, spec in checker.rules.columns(change["node"], checker.context.comm).items() if spec.values and column != "enabled"}
    for column, values in columns.items():
        told = [value for value, pattern in values.items() if pattern.search(checker.plain)] if column not in change["cells"] else []
        # "빅엔디안"처럼 두 칸에 쓰는 말은 어느 칸인지 알 수 없습니다.
        if len(told) == 1 and not any(told[0] in held and held[told[0]].pattern == values[told[0]].pattern for other, held in columns.items() if other != column):
            change["cells"][column] = told[0]


def _replaced(checker: _Check) -> set[str]:
    """이번 변경으로 없어지는 지금 값들입니다. "지금 CHECK_IN인데 VERIFY_IN으로"의 CHECK_IN입니다."""
    def held(column, text):
        if not text:
            return set()
        found = set(strings(json.loads(text))) if column in {"workflowFilter", "actionDataIndex", "dcopItems", "fields"} else {text.strip(), *tokens(text)}
        return {part.casefold() for value in found for part in (value, *(f"{source}.{value}" for source in ("data", "metadata", "param")))}

    rows = {row.key: row for row in checker.context.rows}
    return {value for key, change in checker.made.items() if change["op"] == "SET" and key in rows for column, new in change["cells"].items()
            for value in held(column, rows[key].values.get(column)) - held(column, new)}
