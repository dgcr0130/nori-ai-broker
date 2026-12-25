"""27B가 적은 변경을 질문과 지금 모델에 대조해, TC에 보낼 변경과 되물을 말을 정합니다.

이름과 값은 질문이나 지금 모델에 있는 것만 씁니다. 하나라도 분명하지 않으면 변경안을 만들지 않고 되묻습니다.
"""

import json
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass

from .model_change_context import TEMPLATE, ModelContext, Row, compact
from .model_change_edits import (
    condition_text, expected_value, field_source, field_value, filter_text, leaves, same_value, separator, split_source, tokens, used_sources, with_conditions, with_leaf, with_text,
    with_token, without_leaves, without_text, without_token,
)
from .model_change_request import MAX_CHANGES, OUTSIDE, asked_kinds, meant
from .model_change_words import NUMBERED, SECRET_VALUES, actions_of, beside_kind, in_unit, named, names_in, near, places, relative, spoken, spoken_block, with_called
from .registration import ModelChangeRules

ACTIONS = "추가할지, 수정할지, 삭제할지"
LISTED = {"variableId": "variableides", "reportId": "reportides"}  # 목록에 적는 번호의 종류
NUMBERS = {"startAddress", "readCount", "pollPeriodMs", "wordOffset", "bitIndex"}  # 수만 넣는 칸
SIZES = {"greater_than_or_equal", "less_than_or_equal", "greater_than", "less_than"}


@dataclass(frozen=True)
class Checked:
    changes: tuple[dict, ...] = ()  # TC에 보낼 모양
    missing: tuple[str, ...] = ()  # 되물을 말
    refused: tuple[str, ...] = ()  # 할 수 없는 이유
    absent: tuple[str, ...] = ()  # 이 모델에 없는 종류
    outside: tuple[str, ...] = ()  # 모델의 내용이 아닌 것
    several: bool = False  # 한 번에 만들 수 있는 수를 넘었는지


class _Stop(Exception):
    """이 변경을 더 볼 수 없습니다. 이유는 이미 적었습니다."""


class _Check:
    def __init__(self, context: ModelContext, change: Mapping, rules: ModelChangeRules):
        self.context, self.rules, self.model = context, rules, change["model"]
        self.text = "\n".join(change["questions"])
        self.asked = "\n".join([*change["questions"][:-1], change["request"] or change["questions"][-1]])
        self.plain = with_called(self.asked)
        self.messages = [node for node in context.nodes if rules.kinds[node].message]
        self.made: dict[tuple, dict] = {}
        self.missing: list[str] = []
        self.refused: list[str] = []
        self.absent: list[str] = []  # 이 모델에 없는 종류
        self.touched: list[Row] = []  # 바꾸거나 본뜬 행
        self.sources = used_sources((row.json("actionDataIndex") for row in context.of("workflow")), (row.json("workflowFilter") for row in context.of("workflow")))
        self.used: set[str] = set()  # 값을 옮겨 온 다른 행의 이름
        self.either = False  # "또는"을 답에 담았는지
        self.items: list[Mapping] = []  # 27B가 적은 변경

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
        return like if like and self.rules.copy.search(self.plain) else None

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
        if len(rows) > 1:
            by_action = [row for row in rows if row.values.get("actionName") and spoken(row.values["actionName"], self.asked)]
            rows = by_action if len(by_action) == 1 else rows
        if len(rows) == 1:
            return rows[0].owner
        if rows:
            self.ask(f"{self.label(node)} {named(name, '은', '는')} {label} {'·'.join(row.owner for row in rows)}에 모두 있습니다. 어느 {label}인지 알려 주세요.")
        if len(found := {row.owner for row in likes}) == 1:
            return found.pop()
        whole = self.context.whole(node) and (node != "plc-register" or self.context.whole("plc-group"))
        if len(owners) == 1 and whole:
            return owners[0]
        self.ask(f"{self.label(node)} {named(name, '을', '를')} 넣을 {label} 이름을 알려 주세요." + (f" 지금은 {'·'.join(owners)}이 있습니다." if owners else ""))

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
        self.ask(f"{self.label(node)} {name}의 종류가 {', '.join(row.type for row in rows) or ', '.join(types)} 가운데 무엇인지 알려 주세요.")

    # ------------------------------------------------------------ 값

    def elsewhere(self, said, name) -> bool:
        """값이 아니라 모델이나 바꿀 행, 종류를 부른 말인지입니다. 그 말을 두 번 했으면 하나는 값일 수 있습니다."""
        if not re.search("[A-Za-z0-9가-힣]", said) or re.match(rf"{re.escape(name)}\s*[=:]", said, re.I):
            return True
        own = {held.casefold() for held in (self.model, self.context.name, name) if held}
        called = said.casefold() in own or any(pattern.fullmatch(said) for pattern in (self.rules.model, self.rules.message, *(kind.pattern for kind in self.rules.kinds.values())))
        return called and len(places(said, self.asked)) < 2

    def other_kind(self, said, node) -> bool:
        """번호 앞에 다른 종류를 부른 말인지입니다. "이벤트 6001"의 6001은 Report가 아닙니다."""
        spots = places(said, self.plain) if said.isdigit() else []
        kinds = [kind.pattern.pattern for other, kind in self.rules.kinds.items() if other != node]
        return bool(spots) and all(any(re.search(rf"(?:{kind})\s*$", self.plain[:place.start()], re.I) for kind in kinds) for place in spots)

    def told_number(self, label, value) -> bool:
        """ "값 90"처럼 칸을 부르고 바로 말한 수가 이 값과 다른지입니다. 행을 하나만 바꿀 때만 봅니다."""
        found = re.findall(rf"{re.escape(label)}\s*(?:은|는|을|를|:|=)?\s*(\d+(?:[.,]\d+)*)(?![\d.,]*\s*(?:에서|을|를|말고|인|이))", self.plain)
        return len(self.items) == 1 and len(set(found)) == 1 and found[0].replace(",", "") != value

    def misplaced(self, said, node, name) -> bool:
        """여러 행의 값을 말했을 때, 다른 행에 말한 값인지입니다. 이 행의 이름 뒤에 다른 수를 말했을 때만 압니다."""
        others = [other for item in self.items if (other := (item["name"] or "").strip()) and other.casefold() != name.casefold() and item["kind"] == node]
        spots = places(name, self.plain)
        if not others or len(spots) != 1:
            return False
        start = spots[0].end()
        end = min([place.start() for other in others for place in places(other, self.plain) if place.start() >= start], default=len(self.plain))
        own = self.plain[start:end]
        return re.search(r"(?<![A-Za-z0-9_])\d", own) is not None and spoken(said, own) is None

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
            if found is None or not spec.values[found].search(f"{self.asked}\n{name}" if column == "target" else self.asked):
                same = self.same(node, column, value, name)
                if same is None:
                    self.ask(f"{shown}을 {', '.join(spec.values)} 가운데 무엇으로 할지 알려 주세요.")
                return same
            return found
        if column == "template":
            if (block := spoken_block(value, self.text)) is None:
                self.ask(f"{shown}에 넣을 글자를 그대로 알려 주세요.")
            return self.whole_block(block, shown)
        number = re.fullmatch(r"-?\d+(?:,\d{3})*(?:\.\d+)?", value)
        if column in NUMBERS and not number and in_unit(value, self.asked, spec.unit) is None:
            self.ask(f"{shown}에 넣을 수를 알려 주세요.")
        plain = value.replace(",", "") if number and re.fullmatch(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?", value) else value
        unit = spec.unit or self.unit(node, name)
        if (turned := in_unit(plain, self.asked, unit)) is not None:
            if relative(turned, self.asked):
                self.ask(self.absolute(node, column, name, shown))
            return turned
        if number and relative(plain, self.asked):
            self.ask(self.absolute(node, column, name, shown))
        part = number and re.search(rf"(?<![\d,]){re.escape(plain)}(?:,\d{{3}})+(?!\d)", self.asked) and len(places(plain, self.asked)) < 2  # `7,000`의 7입니다
        found = spoken(plain, self.text)
        if found and (part or self.elsewhere(found, name) or self.told_number(spec.label, plain) or column == "value" and (self.misplaced(found, node, name) or any(row.name != name for row in self.rows(node, found)))):
            self.ask(f"{shown}에 넣을 새 값을 알려 주세요.")
        if found and found != plain and any(row.values.get(column) == plain for row in self.rows(node, name)):
            return plain  # 지금 값을 그대로 적은 것이라, 질문에 대소문자만 다르게 나온 글로 바꾸지 않습니다
        if found:
            return found.replace(",", "") if number else found
        if (same := self.same(node, column, value, name)) is not None:
            return same
        self.ask(f"{shown}에 넣을 글자를 그대로 알려 주세요.")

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
            if re.search("[가-힣]", line):
                self.ask(f"{shown}이 어디까지인지 알려 주세요. 본문만 따로 적어 주시면 됩니다.")
            block += f"\n{line}"
        return block

    def absolute(self, node, column, name, shown) -> str:
        row = next(iter(self.rows(node, name)), None)
        now = row.values.get(column) if row else None
        return f"{shown}을 얼마로 할지 새 값을 알려 주세요." + (f" 지금 값은 {now}입니다." if now else "")

    def unit(self, node, name) -> str | None:
        """파라미터의 설명이나 이름에 적힌 시간 단위입니다."""
        row = next(iter(self.rows(node, name)), None)
        text = f"{(row.values.get('description') if row else None) or ''} {name}"
        if re.search(r"\(\s*ms\s*\)|밀리\s*초|(?<![A-Za-z])ms(?![A-Za-z])|_MS(?![A-Za-z])", text, re.I):
            return "ms"
        return "s" if re.search(r"\(\s*초\s*\)|(?<![가-힣])초(?![가-힣])|_SEC(?![A-Za-z])", text, re.I) else None

    def same(self, node, column, value, name) -> str | None:
        """질문이 이름을 부른 다른 행의 값입니다. "A를 B와 같은 값으로"의 B입니다."""
        found = [row for row in self.context.of(node) if row.name.casefold() != name.casefold() and row.values.get(column) == value and row.readable(column) and spoken(row.name, self.asked)]
        self.touched += found
        self.used |= {row.name for row in found}
        return value if found else None

    def description(self, node, value) -> bool:
        """설명으로 말한 글인지입니다. 말하지 않은 설명을 붙인 것이면 버립니다."""
        if value is None or self.rules.describe.search(self.asked):
            return True
        value = value.strip()
        if any(value and value in part for pair in re.findall(r"\(([^()\n]+)\)|‘([^’\n]+)’|“([^”\n]+)”|\"([^\"\n]+)\"|'([^'\n]+)'", self.asked) for part in pair):
            return True
        kinds = [kind.pattern for kind in self.rules.kinds.values()]
        return (re.search("[가-힣]{2}", value) is not None and spoken(value, self.asked) is not None and not names_in(value, self.rules)
                and not any(pattern.search(value) for pattern in (*kinds, self.rules.message, self.rules.edit)))

    # ------------------------------------------------------------ 변경 하나

    def change(self, item) -> None:
        action, node, raw = item["action"], item["kind"], (item["name"] or "").strip().strip("'\"‘’“”")
        like = self.said_like(item)
        raw = raw or self.number(item) or ""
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
        if written is None and not (rows and meant(rows[0], self.context.of(node), self.asked, self.rules)):
            self.ask(f"{self.label(node)}의 이름을 알려 주세요.")
        name = rows[0].name if rows else written
        if (not rows and (self.elsewhere(name, "") or "=" in name and name not in names_in(self.asked, self.rules) and not self.rules.kinds[node].message) or self.other_kind(name, node)
                or any(entry["value"] and spoken(name, entry["value"]) for entry in item["values"]) and len(places(name, self.asked)) < 2):
            self.ask(f"{self.label(node)}의 이름을 알려 주세요.")
        likes = self.rows(node, like) if like else []
        if like and action == "ADD" and not likes:
            self.ask(f"본뜰 {self.label(node)} {named(like, '이', '가')} 이 모델에 없습니다." + self.others(node, like))
        verbs = actions_of(written, self.plain, self.rules)
        if action == "ADD" and not rows and verbs and "ADD" not in verbs and not like and not beside:
            action = "SET"  # 새로 만들라고 하지 않은 없는 이름입니다
        if action != "ADD" and "ADD" not in verbs and not rows and not any(key[0] == node and key[3] == name for key in self.made):
            self.ask(self.unheld(node, name, action))  # 업무나 종류를 되물어도 고칠 행이 없습니다
        key_type = self.type(item, node, name, likes)
        if action == "ADD" and likes and self.rules.kinds[node].owner and len(likes) > 1 and not (item.get("owner") and spoken(item["owner"], self.text)):
            keys = [(node, row.owner, key_type, name) for row in likes]  # 본뜰 Flow가 여러 업무에 있으면 업무마다 하나씩입니다
        else:
            keys = [(node, self.owner(item, node, name, action, likes), key_type, name)]
        for key in keys:
            self.one(item, action, key, next((row for row in likes if row.owner == key[1]), likes[0] if likes else None), verbs)

    def others(self, node, name) -> str:
        found = near(name, (row.name for row in self.context.of(node)))
        return f" 이름이 비슷한 것은 {', '.join(found)}입니다. 어느 것인지 알려 주세요." if found else " 이름을 확인해 주세요."

    def unheld(self, node, name, action) -> str:
        return (f"{named(f'{self.label(node)} {name}', '은', '는')} 이 모델에 없습니다." + self.others(node, name)
                + (" 새로 만들려면 추가해 달라고 말씀해 주세요." if action == "SET" else ""))

    def one(self, item, action, key, like, verbs) -> None:
        node, owner, kind_type, name = key
        shown = f"{self.label(node)} {name}"
        row = next((row for row in self.context.of(node) if row.key == key), None)
        made = self.made.get(key)
        if action == "SET" and row is not None and not item.get("parts") and self.added(name, item["values"]):
            action = "ADD"
        if action == "ADD" and row is not None and node in {"reportides", "eventides"} and not like and any(part["edit"] == "ADD" for part in item.get("parts") or []) and self.into(node, name):
            action = "SET"  # "Report 40에도 넣어 줘"는 있는 목록에 더하는 것입니다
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
            if "REMOVE" not in verbs:
                self.ask(f"{named(shown, '을', '를')} {ACTIONS} 알려 주세요.")
            if self.inside(node, name):
                self.ask(f"{named(shown, '을', '를')} 통째로 삭제할지, 그 안의 무엇을 뺄지 알려 주세요.")
            self.touched.append(row)
            self.put(key, "REMOVE", {}, None)
            return
        source = row if action == "SET" else like
        if source is not None:
            self.touched.append(source)
        if action == "SET" and row is not None and item["same_as"] and not item["values"] and not item.get("parts"):
            cells = self.copied(item, row)
        else:
            cells = self.cells(item, action, key, source)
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
        elif row is not None and cells and all(row.readable(column) and (row.values[column] or None) == value for column, value in cells.items()):
            self.refuse(f"{shown}의 {'·'.join(self.rules.kinds[node].columns[column].label for column in cells)}은 이미 말씀하신 값과 같습니다.")
        self.put(key, "SET" if action == "SET" and (made is None or made["op"] == "SET") else "ADD", cells, like)
        if action == "ADD" and like is not None and self.rules.kinds[node].message:
            self.flows_like(name, like)

    def inside(self, node, name) -> bool:
        """ "그 Flow에서 조건을 빼 줘"처럼 행이 아니라 행 안의 것을 빼라는 말인지입니다."""
        kinds = "|".join(f"(?:{pattern.pattern})" for pattern in (self.rules.message, *(kind.pattern for kind in self.rules.kinds.values())))
        parts = r"조건|필터|필드|본문|템플릿|목록|설명|연결|DCOP"
        spots = places(name, self.plain)
        # 이름 뒤에 바로 이 종류를 부르면("LOT_END 메시지의 Flow") 그 행을 부른 말입니다.
        own = self.rules.kinds[node].pattern.pattern
        after = rf"\s*(?:(?:{kinds})\s*)*(?:(?:에서|의|에\s*(?:있는|연결된|걸린|들어\s*있는))(?!\s*(?:{own}))|(?:{parts}))"
        return bool(spots) and all(re.match(after, self.plain[place.end():], re.I) for place in spots)

    def into(self, node, name) -> bool:
        """ "Report 40에 넣어 줘"처럼 그 행 안에 더하라는 말인지입니다. "Report 40을 만들고"는 아닙니다."""
        spots = places(name, self.plain)
        return bool(spots) and all(re.match(rf"\s*번?\s*(?:(?:{self.rules.kinds[node].pattern.pattern})\s*)?(?:에다가?|에도|에는|에|의|쪽에)(?![가-힣])", self.plain[place.end():], re.I) for place in spots)

    def added(self, name, values) -> bool:
        """있는 이름을 새로 더하라고 했는지입니다. 그 행에 무엇을 더하라는 말("Y에 설명 추가")은 아닙니다."""
        if not any(entry["column"] not in {"description", "variableId", "reportId"} for entry in values):
            return False
        for place in places(name, self.plain):
            rest = re.sub(r"^\s*[은는이가을를]?", "", self.plain[place.end():])
            verb = self.rules.create.search(rest)
            between = rest[:verb.start()] if verb else ""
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

    def copied(self, item, row) -> dict:
        """ "A를 B와 같은 값으로"를 값 없이 적은 것입니다."""
        others = self.rows(row.node, spoken(item["same_as"], self.text) or item["same_as"])
        column = {"model-parameter": "value"}.get(row.node)
        if row.node == "workflow":
            column = "workflowFilter" if re.search(r"조건|필터", self.plain) else "actionDataIndex" if re.search(r"필드", self.plain) else None
        if len(others) != 1 or column is None or not others[0].readable(column):
            self.nothing(row.node, row.name, f"{self.label(row.node)} {row.name}")
        self.touched.append(others[0])
        return {column: others[0].values[column]}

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

    def cells(self, item, action, key, source: Row | None) -> dict:
        node, _, _, name = key
        columns, cells = self.rules.columns(node, self.context.comm), {}
        for entry in item["values"]:
            column, value = entry["column"], entry["value"]
            if column not in columns or column == "description" and not self.description(node, value):
                continue
            if column == "variableId" and node == "reportides" or column == "reportId":
                # 본떠 만드는 행의 목록을 새로 말했으면 통째로 정한 것이고, "3002도"처럼 말했으면 본뜰 목록에 더하는 것입니다.
                whole = action == "ADD" and source is not None and not any(re.match(r"\s*번?\s*(?:도(?![가-힣])|까지|[을를]?\s*(?:더|추가|넣))", self.plain[place.end():])
                                                                           for token in tokens(value) for place in places(token, self.plain))
                cells[column] = self.listed(node, column, value, name, None if whole else self.current(cells, key, source, column), source and source.values[column])
            elif column == TEMPLATE:
                cells["actionDataIndex"] = self.with_template(self.value(node, column, value, name), self.current(cells, key, source, "actionDataIndex"))
            elif column == "wordOffset" and value and re.search(rf"주소(?:는|가|를|에|\s|:|=)*\s*{re.escape(value)}(?!\d)", self.asked) and not re.search(r"오프셋|offset", self.asked, re.I):
                self.ask(f"{self.label(node)} {name}의 워드 오프셋을 알려 주세요. 그룹의 시작 주소에서 몇 워드 떨어졌는지입니다.")
            elif action == "ADD" and source is None and value is None:
                continue  # 새 행의 빈 칸은 적지 않아도 같습니다
            else:
                cells[column] = self.value(node, column, value, name)
        self.parts(item, key, source, cells, source if action == "ADD" else None)
        if node == "mdf" and action == "ADD" and source is None and "target" not in cells and (target := self.target()):
            cells["target"] = target
        return cells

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
        for token in found:
            if token not in {*tokens(now), *tokens(before)} and (spoken(token, self.asked) is None or self.elsewhere(token, name) or self.other_kind(token, LISTED[column])):
                self.ask(f"{self.label(node)} {name}에 넣을 {named(self.rules.kinds[node].columns[column].label, '을', '를')} 알려 주세요.")
        verbs = [actions_of(token, self.plain, self.rules) for token in found]
        if now and not set(tokens(now)) <= set(found) and {"SET"} not in verbs:
            for token, verb in zip(found, verbs):
                now = self.item({"edit": "REMOVE" if verb == {"REMOVE"} else "ADD", "name": token}, (node, None, None, name), now, column, before)
            return now
        return separator(before, now).join(dict.fromkeys(found))

    def with_template(self, template, now) -> str | None:
        index = _loaded(now) or {}
        index = {key: value for key, value in index.items() if key != TEMPLATE}
        if template is not None:
            index = {TEMPLATE: template} | index
        return compact(index | {"fields": index.get("fields", {})})

    # ------------------------------------------------------------ 하나씩 고치는 칸

    def repeated(self, part, key, like: Row) -> bool:
        """본뜰 행에 이미 있는 것을 그대로 옮겨 적은 조각인지입니다. 그 이름을 따로 말했으면 말한 것과 같을 때만 버립니다."""
        node, kind, name = key[0], part["kind"], part["name"].strip()
        source, told = (part.get("source") or "").strip(), []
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
            if spoken(name, self.asked) is None:
                return True
            if any(spoken(value, self.asked) is None for value in part["values"]):
                return False  # 조건을 따로 말했으므로 그 값을 되묻습니다
            self.test(leaf["comparison"], name, part["values"])
        elif kind == "dcop":
            if name not in (like.json("dcopItems") or []):
                return False
        elif kind == "item":
            if name not in tokens(like.values["variableId" if node == "reportides" else "reportId"]):
                return False
        elif kind == "text":
            return part["edit"] == "ADD" and not part["old"] and name in (like.values.get("template") or "")
        elif node == "mdf":
            field = next((field for field in like.json("fields") or [] if field["name"] == name), None)
            if field is None or source not in {"", field["var"]} or part["required"] not in {None, field["required"]}:
                return False
            told = [source] if source else []
            if spoken(name, self.asked) and (wanted := self.required()) is not None and wanted != field["required"]:
                told = [""]
        else:
            fields = (like.json("actionDataIndex") or {}).get("fields") or {}
            if name not in fields or part.get("via"):
                return False
            head, path = split_source(source)
            where, held = field_source(fields[name]).split(".", 1)
            if source and (path != held or head not in {None, where}):
                return False
            told = [path] if source else []
        kept = all(re.match(r"\s*(?:조건|필드|항목)?\s*(?:은|는|을|를|도)?\s*(?:그대로|유지)", self.plain[place.end():]) for place in places(name, self.plain))
        if spoken(name, self.asked) and not kept and (actions_of(name, self.plain, self.rules) == {"REMOVE"} or any(spoken(value, self.asked) is None for value in told)):
            self.ask(f"{self.label(node)} {key[3]}에서 {named(name, '을', '를')} 어떻게 할지 알려 주세요. 본뜰 {named(like.name, '과', '와')} 같게 두려면 말씀하지 않으셔도 됩니다.")
        return True

    def parts(self, item, key, source, cells, like: Row | None) -> None:
        node, parts = key[0], [part for part in item.get("parts") or [] if like is None or not self.repeated(part, key, like)]
        added = []
        for part in parts:
            kind = part["kind"]
            if part["edit"] in {"REMOVE", "REMOVE_VALUE"} and not (self.rules.remove.search(self.plain) or self.rules.clear.search(self.plain)
                                                                    or self.rules.comparisons["not_equals"].search(self.plain) or re.search(r"안\s|않|없|제외", self.plain)):
                gone = part["name"].strip() if spoken(part["name"], self.asked) else "그것"  # 27B가 지어낸 글은 보이지 않습니다
                self.ask(f"{self.label(node)} {key[3]}에서 {named(gone, '을', '를')} 뺄지, 다른 값으로 바꿀지 알려 주세요.")
            if kind == "condition" and part["edit"] == "ADD":
                added.append(part)
            elif kind == "condition":
                cells["workflowFilter"] = self.condition(part, key, self.current(cells, key, source, "workflowFilter"))
            elif kind == "dcop":
                cells["dcopItems"] = self.link(part, key, self.current(cells, key, source, "dcopItems"))
            elif kind == "item":
                column = "variableId" if node == "reportides" else "reportId"
                cells[column] = self.item(part, key, self.current(cells, key, source, column), column, source and source.values[column])
            elif kind == "text":
                cells["template"] = self.body(part, key, self.current(cells, key, source, "template"))
            elif node == "mdf":
                cells["fields"] = self.mdf_field(part, key, self.current(cells, key, source, "fields"))
            else:
                cells["actionDataIndex"] = self.flow_field(part, key, self.current(cells, key, source, "actionDataIndex"))
        if added:
            cells["workflowFilter"] = self.conditions(added, key, self.current(cells, key, source, "workflowFilter"))

    def place(self, path, column, name) -> tuple[str, str]:
        """경로가 어디(data, metadata)의 무엇인지입니다."""
        head, rest = split_source(path)
        said = spoken(path.strip(), self.asked) or spoken(rest, self.asked)
        known = found if (found := _spelled(split_source(said)[1] if said else rest, self.sources)) in self.sources else None
        if said is None and known is None or not rest:
            self.ask(f"{column}에 쓸 경로를 글자 그대로 알려 주세요.")
        if known is None and (self.elsewhere(said, name) or "=" in said):
            self.ask(f"{column}에 쓸 경로를 글자 그대로 알려 주세요.")
        rest = known or split_source(said)[1]
        spelled = split_source(said)[0] if said else None
        if spelled or head and re.search(rf"(?<![A-Za-z]){head}(?![A-Za-z])" + (r"|메타\s*데이터" if head == "metadata" else ""), self.asked, re.I):
            return spelled or head, rest
        found = self.sources.get(rest, {})
        return next(iter(found)) if len(found) == 1 else "data", rest

    def transforms(self, part) -> list[str]:
        found = []
        for text in part.get("via") or []:
            shape = re.fullmatch(r"\s*([A-Za-z]+)\s*(?:\(\s*(\d*)\s*\))?\s*", text)
            pattern = self.rules.transforms.get(shape[1].casefold()) if shape else None
            if pattern is None or not pattern.search(self.plain) or shape[2] and spoken(shape[2], self.asked) is None:
                self.ask("값을 어떻게 다듬어 비교하거나 옮길지 알려 주세요. 예를 들면 앞뒤 공백 제거, 대문자로 바꾸기, 앞 4글자입니다.")
            found.append(shape[1].casefold() + (f"({shape[2]})" if shape[2] else ""))
        return found

    def said_tests(self, text) -> set[str]:
        return {found for found, pattern in self.rules.comparisons.items() if pattern.search(text)}

    def near(self, values) -> tuple[list[re.Match], set[str]]:
        """요청에서 값이 있는 자리와, 그 값에 말한 비교 방법입니다."""
        found = [place for value in values for place in places(value, self.plain)]
        # 값 앞의 부호와 값 뒤의 말만 봅니다. 다음 값이나 이름부터는 이 값의 것이 아닙니다.
        return found, set().union(*(self.said_tests(re.search(r"[<>=!≤≥≠\s]*$", self.plain[:place.start()])[0] + re.match(r"[^A-Za-z0-9_]{0,14}", self.plain[place.end():])[0])
                                    for place in found))

    def only_equal(self, found) -> bool:
        """ "앞 2글자가 TT인 것"처럼 같다고만 말했는지입니다."""
        return any(re.match(r"\s*(?:인|일|이면|면|이고|이거나|이라면|라면)(?![가-힣]{2})", self.plain[place.end():]) for place in found)

    def test(self, test, name, values) -> str:
        """비교 방법입니다. 질문이 그 값에 말한 방법과 다르면 되묻습니다."""
        whole = self.said_tests(self.plain)
        found, near = self.near(values)
        near = near if found else whole
        if test == "equals" and not near & {*SIZES, "not_equals"} or test in near or test == "in" and test in whole:
            return test
        if not near - {"in"} and self.only_equal(found):
            return "equals"
        if test in whole and not near & SIZES - {test}:
            return test
        self.ask(f"{named(name, '을', '를')} 어떻게 비교할지 알려 주세요. 같은지, 다른지, 이상·이하·초과·미만인지, 포함하는지 가운데 하나입니다.")

    def kept_test(self, test, held, path, values) -> str:
        """지금 조건을 고칠 때의 비교 방법입니다. 값만 말했으면 지금 방법을 그대로 둡니다."""
        found, near = self.near(values)
        if values and held in {*SIZES, "not_equals", "contains"} and not near - {"in"} and not self.only_equal(found):
            return held
        if test and test != held:
            return self.test(test, path, values)
        if near & {*SIZES, "not_equals"} and held not in near:
            self.ask(f"{path} 조건을 어떻게 비교할지 알려 주세요. 지금은 {held}입니다.")
        return held

    def expected(self, values, test, path, source, name, now: Iterable = ()):
        """비교할 값입니다."""
        found = []
        for value in values:
            value = value.strip()
            said = spoken(value, self.asked) if value and value not in SECRET_VALUES else None
            if said != value and (kept := next((held for held in now if same_value(value, held)), None)) is not None:
                found.append(kept)  # 지금 조건에 있는 값은 그 표기를 그대로 둡니다
                continue
            if not any(same_value(value, held) for held in now) and (said is None or self.elsewhere(said, name)):
                self.ask(f"{path} 조건의 값을 글자 그대로 알려 주세요.")
            if said and split_source(said)[1].casefold() == path.casefold() or test in SIZES and not re.fullmatch(r"-?[\d,.]+", said or value):
                self.ask(f"{path} 조건의 값을 글자 그대로 알려 주세요.")
            text = said.replace(",", "") if said and re.fullmatch(r"\d{1,3}(?:,\d{3})+", said) else said or value
            found.append(expected_value(text, test, self.sources.get(path, {}).get(source, [])))
        if not found:
            self.ask(f"{path} 조건의 값을 알려 주세요.")
        if test == "in":
            return found
        if len(found) > 1:
            self.ask(f"{path} 조건의 값이 {', '.join(map(str, found))} 가운데 무엇인지 알려 주세요.")
        return found[0]

    def conditions(self, parts, key, now) -> str:
        root, added, joins = _loaded(now), [], []
        for part in parts:
            source, path = self.place(part["name"], "조건", key[3])
            test = part["test"] or "equals"
            test = self.test("equals" if test == "in" and len(part["values"]) == 1 else "in" if test == "equals" and len(part["values"]) > 1 else test, path, part["values"])
            if test == "equals" and len(part["values"]) > 1:
                test = "in"
            leaf = {"from": source, "path": path, "comparison": test, "expected": self.expected(part["values"], test, path, source, key[3])}
            leaf |= {"transforms": via} if (via := self.transforms(part)) else {}
            held = [other for _, other in leaves(root)]
            if leaf in held:
                self.refuse(f"{self.label(key[0])} {key[3]}에 {condition_text(leaf)} 조건이 이미 있습니다.")
            joins.append("or" if part["with"] == "OR" and self.rules.either.search(self.plain) else "and")
            if joins[-1] == "and" and test in {"equals", "in"} and any(other.get("path") == path and other.get("from") == source and other.get("comparison") in {"equals", "in"}
                                                                       and not other.get("transforms") for other in held if root and "and" in root):
                self.ask(f"{key[3]} Flow에 {path} 조건이 이미 있습니다. 지금 조건을 바꿀지, 두 값 가운데 하나면 되게 할지 알려 주세요.")
            if joins[-1] == "and" and any(self.replaces(leaf, other) for other in held):
                self.ask(f"{key[3]} Flow에 {path} 조건이 이미 있습니다. 지금 조건을 바꿀지, 조건을 하나 더 넣을지 알려 주세요. 지금 조건은 {filter_text(root)}입니다.")
            added.append(leaf)
        self.either |= "or" in joins or any(leaf["comparison"] == "in" for leaf in added)
        among = set(joins[1:]) or {"and"}
        if len(among) > 1:
            self.ask("조건들을 어떻게 묶을지 알려 주세요. 모두 만족해야 하는지, 하나만 만족해도 되는지입니다.")
        if root is None and joins[0] == "or" and len(added) > 1:
            among = {"or"}
        return compact(with_conditions(root, added, among.pop(), joins[0]))

    def replaces(self, leaf, held) -> bool:
        """함께 두면 뜻이 겹치거나 어긋나서, 더하는 것이 아니라 바꾸라는 말일 수 있는 조건인지입니다."""
        if (leaf["from"], leaf["path"]) != (held.get("from"), held.get("path")) or leaf.get("transforms") or held.get("transforms"):
            return False
        old, new = str(held.get("comparison")), leaf["comparison"]
        if old.split("_")[0] in {"greater", "less"} and old.split("_")[0] == new.split("_")[0]:
            return True
        return old in {"equals", "in"} and new in {"equals", "in"} and any(spoken(str(value), self.asked) for value in _values(held))

    def leaf(self, part, key, root) -> tuple[tuple, dict]:
        """고치거나 뺄 조건 하나입니다. 둘 이상으로 읽히면 되묻습니다."""
        head, path = split_source(part["name"])
        held = [(trail, leaf) for trail, leaf in leaves(root) if str(leaf.get("path")).casefold() == path.casefold() and head in {None, leaf.get("from")}]
        if not held:
            self.ask(f"{self.label(key[0])} {key[3]}에 {path if spoken(path, self.asked) else '말씀하신'} 조건이 없습니다." + (f" 지금 조건은 {filter_text(root)}입니다." if root else " 지금은 조건이 없습니다."))
        if spoken(path, self.asked) is None and len(list(leaves(root))) > 1 and not any(spoken(str(value), self.asked) for _, leaf in held for value in _values(leaf)):
            self.ask(f"어느 조건인지 알려 주세요. 지금 조건은 {filter_text(root)}입니다.")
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
            if not self.rules.every.search(self.plain):
                self.ask(f"어느 조건을 뺄지 알려 주세요. 지금 조건은 {filter_text(root)}입니다.")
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
        new_values = [value for value in part["values"] if not any(same_value(value, held) for held in now_values)]
        if edit == "SET" and leaf["comparison"] == "in" and part["test"] in {None, "in", "equals"} and new_values and len(new_values) == len(part["values"]) and not part["old"] and all(
                actions_of(value, self.plain, self.rules) == {"ADD"} for value in new_values):
            edit = "ADD_VALUE"  # "목록에 P4도 넣어 줘"를 바꾸는 것으로 적었습니다
        if edit == "ADD_VALUE" and any(re.match(r"\s*(?:으로|로)(?![가-힣])", self.plain[place.end():]) for value in new_values for place in places(value, self.plain)) and any(
                re.match(r"\s*[을를]", self.plain[place.end():]) for value in now_values for place in places(str(value), self.plain)):
            self.ask(f"{key[3]} Flow의 {path} 조건에서 {', '.join(map(str, now_values))} 대신 {', '.join(new_values)}만 되게 할지, 함께 되게 할지 알려 주세요.")
        if edit == "ADD_VALUE":
            if leaf["comparison"] not in {"in", "equals"}:
                self.ask(f"{path} 조건은 {condition_text(leaf)}입니다. 어떻게 바꿀지 알려 주세요.")
            new = self.expected(part["values"], "in", path, source, key[3])
            if any(same_value(value, held) for value in new for held in now_values):
                self.refuse(f"{key[3]} Flow의 {path} 조건에 {', '.join(map(str, new))} 값이 이미 있습니다.")
            changed |= {"comparison": "in", "expected": [*now_values, *new]}
            self.either = True
        elif edit == "REMOVE_VALUE":
            gone = self.expected(part["values"], "in", path, source, key[3], now_values)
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
            test = self.kept_test(wanted, leaf["comparison"], path, values)
            if part["old"] and part["test"] != "in":
                values = [value for value in values if not same_value(value, part["old"])] or values
            if values and test == "equals" and len(values) > 1:
                test = "in"
            if values and leaf["comparison"] == "in" and part["test"] in {None, "in"} and part["old"] and len(now_values) > 1 and any(same_value(part["old"], held) for held in now_values):
                new = self.expected(values, "in", path, source, key[3], now_values)  # 목록의 값 하나를 다른 값으로 바꾸는 말입니다
                if len(values) == 1:
                    changed["expected"] = [new[0] if same_value(value, part["old"]) else value for value in now_values]
                else:
                    changed["expected"] = new
            elif values:
                if test == "in" and len(values) == 1 and part["test"] is None:
                    test = "equals"
                changed |= {"comparison": test, "expected": self.expected(values, test, path, source, key[3], now_values if test == "in" else ())}
            elif test != leaf["comparison"]:
                changed["comparison"] = test
                changed["expected"] = [*now_values] if test == "in" else expected_value(str(now_values[0]), test, [now_values[0]])
            elif not part.get("via"):
                self.ask(f"{path} 조건을 어떻게 바꿀지 알려 주세요. 지금은 {condition_text(leaf)}입니다.")
            if via := self.transforms(part):
                changed["transforms"] = via
            self.either |= test == "in"
        return compact(with_leaf(root, trail, changed))

    def link(self, part, key, now) -> str | None:
        """Flow와 DCOP 항목의 연결입니다."""
        linked, shown = _loaded(now) or [], f"{self.label(key[0])} {key[3]}"
        if part["name"].strip() == "*" and part["edit"] == "REMOVE" and self.rules.every.search(self.plain):
            return None
        name = self.known(part["name"], [row.name for row in self.context.of("dcop-itemes")] + linked, "DCOP 항목", key[3])
        if part["edit"] == "ADD":
            if name in linked:
                self.refuse(f"{shown}에 DCOP 항목 {named(name, '이', '가')} 이미 연결되어 있습니다.")
            return compact(sorted([*linked, name]))
        if name not in linked:
            self.refuse(f"{shown}에 DCOP 항목 {named(name, '이', '가')} 연결되어 있지 않습니다.")
        left = [other for other in linked if other != name]
        return compact(left) if left else None

    def known(self, name, names, label, own) -> str:
        """질문이 부른 이름입니다. 지금 모델에 있으면 모델의 표기입니다."""
        said = spoken(name.strip(), self.asked)
        if said is None or said not in names and self.elsewhere(said, own):
            self.ask(f"{label}의 이름을 글자 그대로 알려 주세요.")
        return _spelled(said, names)

    def item(self, part, key, now, column, before) -> str | None:
        """Report의 변수나 Event의 Report를 하나 더하거나 뺍니다. 구분 글자는 이번 변경 전의 목록(`before`)을 따릅니다."""
        label, shown = self.rules.kinds[key[0]].columns[column].label, f"{self.label(key[0])} {key[3]}"
        name = self.known(part["name"], tokens(now), label, key[3])
        if name not in tokens(now) and self.other_kind(name, LISTED[column]):
            self.ask(f"{shown}에 넣을 {named(label, '을', '를')} 알려 주세요.")
        if part["edit"] == "ADD":
            if name in tokens(now):
                self.refuse(f"{shown}에 {label} {named(name, '이', '가')} 이미 있습니다.")
            return with_token(now, name, separator(before, now))
        if name not in tokens(now):
            self.refuse(f"{shown}에 {label} {named(name, '이', '가')} 없습니다.")
        return without_token(now, name)

    def flow_field(self, part, key, now) -> str:
        index = _loaded(now) or {}
        fields, shown = dict(index.get("fields") or {}), f"{self.label(key[0])} {key[3]}"
        if part["edit"] == "REMOVE" and part["name"].strip() == "*" and self.rules.every.search(self.plain):
            return compact(index | {"fields": {}})
        name = self.known(part["name"], fields, "필드", key[3])
        if part["edit"] == "REMOVE":
            if name not in fields:
                self.refuse(f"{shown}에 {name} 필드가 없습니다.")
            del fields[name]
            return compact(index | {"fields": fields})
        if part["edit"] == "ADD" and name in fields:
            self.refuse(f"{shown}에 {name} 필드가 이미 있습니다.")
        if part["edit"] == "SET" and name not in fields and "ADD" not in actions_of(name, self.plain, self.rules):
            self.ask(f"{shown}에 {name} 필드가 없습니다. 지금 필드는 {', '.join(fields) or '없습니다'}입니다.")
        if part["edit"] == "SET" and not part["source"] and not part.get("via"):
            self.ask(f"{shown}의 {name} 필드에 넣을 값의 경로를 알려 주세요.")
        held = fields.get(name)
        given = (part["source"] or "").strip()
        if held is not None and given:
            where, now_path = field_source(held).split(".", 1)
            head, path = split_source(given)
            same = path == now_path and head in {None, where}
            if same and not self.apart(path, name) or not same and self.only_name(path, name):
                if not part.get("via"):
                    self.ask(f"{shown}의 {name} 필드에 넣을 값의 경로를 알려 주세요.")
                given = ""  # 다듬는 방법만 말했으므로 경로는 그대로 둡니다
            elif same:
                given = ""
        if given and split_source(given)[1].casefold() != name.casefold() and not self.apart(split_source(given)[1], name):
            self.ask(f"{shown}의 {name} 필드에 넣을 값의 경로를 글자 그대로 알려 주세요.")
        if given and (given == name and re.search(rf"{re.escape(name)}\s*[은는]\s*(?!{re.escape(name)})[A-Za-z][\w.]*\s*(?:에서|으로|로)", self.plain)):
            self.ask(f"{name} 필드에 넣을 값의 경로를 알려 주세요.")
        if given or held is None:
            source, path = self.place(given or name, f"{name} 필드", key[3])
        else:
            source, path = (held.get("from", "data"), held["path"]) if isinstance(held, dict) else ("data", held)
        transforms = self.transforms(part) or (list(held.get("transforms") or []) if isinstance(held, dict) else [])
        value = field_value(source, path, transforms)
        # 지금 있는 필드의 모양은 바꾸지 않습니다.
        fields[name] = {"from": source, "path": path} | ({"transforms": transforms} if transforms else {}) if isinstance(held, dict) else value
        return compact(index | {"fields": fields})

    def mdf_field(self, part, key, now) -> str | None:
        fields, shown = list(_loaded(now) or []), f"{self.label(key[0])} {key[3]}"
        name = self.known(part["name"], [field["name"] for field in fields], "필드", key[3])
        held = next((field for field in fields if field["name"] == name), None)
        if part["edit"] == "REMOVE":
            if held is None:
                self.refuse(f"{shown}에 {name} 필드가 없습니다.")
            left = [field for field in fields if field is not held]
            return compact(left) if left else None
        if part["edit"] == "ADD" and held is not None:
            self.refuse(f"{shown}에 {name} 필드가 이미 있습니다.")
        if held is None and part["edit"] == "SET" and "ADD" not in actions_of(name, self.plain, self.rules):
            self.ask(f"{shown}에 {name} 필드가 없습니다. 지금 필드는 {', '.join(field['name'] for field in fields) or '없습니다'}입니다.")
        required = part["required"] if part["required"] is not None and self.required() is not None else None
        given = (part["source"] or "").strip()
        if held is not None and given == held["var"]:
            variable = given if self.apart(given, name) else None  # 바꾸지 않은 변수를 함께 적었습니다
        else:
            variable = self.variable(given, key[3]) if given and not self.only_name(given, name) else None
        if held is None:
            made = {"name": name, "var": variable or self.default_variable(name), "required": True if required is None else required}
            return compact([*fields, made])
        if variable is None and required is None:
            self.ask(f"{shown}의 {name} 필드에서 무엇을 바꿀지 알려 주세요.")
        changed = held | ({"var": variable} if variable else {}) | ({"required": required} if required is not None else {})
        return compact([changed if field is held else field for field in fields])

    def required(self) -> bool | None:
        """필수로 하라고 했는지, 선택으로 하라고 했는지입니다. 말하지 않았으면 None입니다."""
        if re.search(r"선택|optional|필수\s*(?:는\s*)?(?:아니|아닌|아님|해제|말고)|없어도", self.plain, re.I):
            return False
        return True if re.search(r"필수|required|꼭|반드시", self.plain, re.I) else None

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
        if said is None or self.elsewhere(said, name) or "=" in said:
            self.ask("필드에 넣을 값의 이름(변수)을 글자 그대로 알려 주세요.")
        return said

    def default_variable(self, name) -> str:
        """값의 이름을 말하지 않은 필드입니다. 같은 이름의 필드가 지금 모델에서 한 가지 값만 쓰면 그것이고, 아니면 필드 이름입니다."""
        used = {field["var"] for row in self.context.of("mdf") for field in row.json("fields") or [] if field.get("name") == name}
        return used.pop() if len(used) == 1 else name

    def body(self, part, key, now) -> str | None:
        shown = f"{self.label(key[0])} {key[3]}의 본문"
        text = spoken_block(part["name"], self.asked)
        if text is None:
            self.ask(f"{shown}에서 고칠 글을 글자 그대로 알려 주세요.")
        old = part["old"]
        if part["edit"] == "ADD":
            if re.search(r"(?:앞|위)(?:에|쪽)|맨\s*(?:앞|위)|처음에|첫\s*줄|사이", self.plain):
                self.ask(f"{shown}에서 어느 글 뒤에 넣을지 알려 주시거나, 본문 전체를 새로 적어 주세요.")
            if old is None and re.search(r"(?:뒤|다음|아래|밑)에", self.plain) and not re.search(r"맨\s*(?:뒤|끝|아래|밑)|마지막", self.plain):
                self.ask(f"{shown}에서 어느 글 뒤에 넣을지 알려 주세요.")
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


def _loaded(text: str | None):
    return json.loads(text) if text else None


def _values(leaf) -> list:
    expected = leaf.get("expected")
    return list(expected) if isinstance(expected, list) else [expected]


def check(output: Mapping, context: ModelContext, change: Mapping, rules: ModelChangeRules) -> tuple[Checked, list[Row]]:
    """TC에 보낼 변경과 되물을 말입니다. 함께 쓴 행은 답의 근거 범위에 씁니다."""
    checker = _Check(context, change, rules)
    outside, absent = [], checker.absent
    for item in output["changes"]:
        if item["kind"] == OUTSIDE:
            words = (item["name"] or "").split()
            outside.append(next((said for size in range(len(words), 0, -1) if (said := spoken(" ".join(words[:size]), checker.text))), ""))
        elif item["kind"] not in context.nodes:
            absent.append(rules.kinds[item["kind"]].label)
        else:
            checker.items.append(item)
    for item in checker.items:
        try:
            checker.change(item)
        except _Stop:
            pass
    spare = change.get("new")
    if not output["changes"] and not spare:
        # 이 모델에 없는 종류만 말했으면 무엇을 바꿀지 되물을 것이 없습니다.
        said, gone = asked_kinds(context, checker.asked, rules)
        absent = [] if said else [rules.kinds[node].label for node in gone]
    if checker.items and not checker.missing and not checker.refused:
        if (re.search(r"이거나|또는|혹은|거나\s", checker.plain) and not checker.either
                and any(part["kind"] == "condition" for item in checker.items for part in item.get("parts") or [])):
            checker.ask("조건을 모두 만족할 때인지, 하나만 만족해도 되는지 알려 주세요.", stop=False)
        unused = _unused_names(checker, output, change)
        if unused and len(output["changes"]) == MAX_CHANGES:
            return Checked(several=True), []
        for name in unused:
            checker.ask(f"{named(name, '을', '를')} 어떻게 바꿀지 알려 주세요.", stop=False)
        for line in _left_out(checker):
            checker.ask(line, stop=False)
    if not (checker.made or checker.missing or checker.refused or outside or absent or spare):
        checker.ask("무엇을 어떻게 바꿀지 이름과 새 값을 함께 알려 주세요.", stop=False)
    made = tuple(checker.made.values())
    if len(made) > MAX_CHANGES:
        return Checked(several=True), []
    return Checked(made, tuple(checker.missing), tuple(checker.refused), tuple(dict.fromkeys(absent)), tuple(dict.fromkeys(outside))), checker.touched


def _left_out(checker: _Check) -> Iterable[str]:
    """요청이 말했지만 변경에 없는 종류, 번호와 설명입니다."""
    rules, plain, made = checker.rules, checker.plain, list(checker.made.values())
    nodes = {change["node"] for change in made}
    for node in checker.context.nodes:
        kind = rules.kinds[node]
        if node not in nodes and not kind.message and re.search(rf"(?:{kind.pattern.pattern})\s*도(?![가-힣])", plain, re.I):
            yield f"{kind.label}는 무엇을 어떻게 할지 이름과 함께 알려 주세요."
    said = " ".join(_strings([made, checker.items]))
    replaced = _replaced(checker)
    numbered = {row.name for node in ("variableides", "reportides", "eventides") if node in checker.context.nodes for row in checker.context.of(node) if row.name.isdigit()}
    for number in dict.fromkeys(re.findall(r"(?<![A-Za-z0-9_.,])\d+(?![A-Za-z0-9_.])", plain)):
        if number in replaced and actions_of(number, plain, rules) != {"REMOVE"}:
            continue  # "지금 1101인데 2101로"의 1101입니다. 지우라고 한 번호이면 빠뜨린 변경일 수 있습니다
        if number in numbered and spoken(number, said) is None and not any(rules.excepted.search(plain[place.end():place.end() + 14]) for place in places(number, plain)):
            yield f"{number}에 대해 무엇을 어떻게 할지 알려 주세요."
    described = re.search(rf"(?:{rules.describe.pattern})\s*(?:은|는|을|를|에|:|=)\s*(?!그대로|비|없|필요)", plain, re.I)
    if described and any(change["op"] != "REMOVE" for change in made) and not any("description" in change["cells"] for change in made):
        if any("description" in rules.kinds[change["node"]].columns for change in made):
            yield "설명에 넣을 글을 그대로 알려 주세요."
    for change in made:
        if change["op"] != "ADD" or change["like"] or len(made) > 1:
            continue
        for column, spec in rules.columns(change["node"], checker.context.comm).items():
            told = [value for value, pattern in (spec.values or {}).items() if pattern.search(plain)]
            if len(told) == 1 and column not in change["cells"] and column != "enabled":
                yield f"{rules.kinds[change['node']].label} {change['name']}의 {named(spec.label, '을', '를')} {told[0]}로 할지 알려 주세요."


def _strings(value) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for part in value.values():
            yield from _strings(part)
    elif isinstance(value, (list, tuple)):
        for part in value:
            yield from _strings(part)


def _replaced(checker: _Check) -> set[str]:
    """이번 변경으로 없어지는 지금 값들입니다. "지금 CHECK_IN인데 VERIFY_IN으로"의 CHECK_IN입니다."""
    def held(column, text):
        if not text:
            return set()
        found = set(_strings(json.loads(text))) if column in {"workflowFilter", "actionDataIndex", "dcopItems", "fields"} else {text.strip(), *tokens(text)}
        return {part.casefold() for value in found for part in (value, *(f"{source}.{value}" for source in ("data", "metadata", "param")))}

    rows = {row.key: row for row in checker.context.rows}
    return {value for key, change in checker.made.items() if change["op"] == "SET" and key in rows for column, new in change["cells"].items()
            for value in held(column, rows[key].values.get(column)) - held(column, new)}


def _unused_names(checker: _Check, output, change) -> list[str]:
    """요청이 불렀지만 변경에 들어가지 않은 이름입니다. 말없이 빠뜨리지 않으려고 되묻습니다."""
    from .model_change import find_target

    rules, plain = checker.rules, checker.plain
    spare = change.get("new") or {}
    held = [checker.model, checker.context.name, *change["several"], *_strings(spare)]
    held += checker.used
    held += [find_target(text, rules).name for text in change["questions"]]
    known = {name.casefold() for name in held if name}
    texts = [*_strings(output["changes"]), *_strings(list(checker.made.values()))]
    texts += [f"{source}.{text}" for text in list(texts) for source in ("data", "metadata", "param")]
    # 지금 값과 같은 이름이어도 "CHECK_IN 메시지"처럼 있는 행으로 불렀으면 빠뜨린 변경일 수 있습니다.
    replaced = _replaced(checker) - {name.casefold() for name in beside_kind(plain, rules) if any(row.name.casefold() == name.casefold() for row in checker.context.rows)}
    rows = [text for row in checker.touched for text in (row.name, *filter(None, row.values.values()))]

    def explained(name):
        """바꿀 것이 아니라 행을 가리키거나 그대로 두라고 부른 이름인지입니다."""
        after = [plain[place.end():place.end() + 14] for place in places(name, plain)]
        return any(rules.excepted.search(text) for text in after) or any(spoken(name, text) for text in rows) and any(
            re.search(r"쓰는|쓰고\s*있|사용하는|실행하는|부르는|보내는|있는|연결된|처리하는|에서", text) for text in after)

    return [name for name in names_in(checker.asked, rules)
            if name.casefold() not in known | replaced and not any(spoken(name, text) for text in texts) and not explained(name)]
