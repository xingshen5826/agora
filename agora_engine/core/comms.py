"""Agora 四频道外交通信内核（core/comms.py，100% 纯 Python 标准库零依赖）。

支持四类严格信息隔离的通信频道：
1. public  ：世界公聊 / 公开外交照会（全图 12 国可见）
2. faction ：阵营内部群聊（仅同阵营成员可见）
3. group   ：自由拉群 / 多边私密密谈室（任意城邦可拉 2~5 国建群，支持跨阵营密谋，仅群成员可见）
4. private ：1v1 私聊（仅收发双方可见）

设计目标：
- 为 12 国 LLM 沙盒、浏览器前端 JSON 聊天栏（V2 Game Bridge）与小说工坊（V2 Novel Studio）
  提供统一且轻量的结构化通信日志与严格权限过滤视图。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ChannelKind(str, Enum):
    PUBLIC = "public"
    FACTION = "faction"
    GROUP = "group"
    PRIVATE = "private"


@dataclass
class GroupChannel:
    group_id: str
    name: str
    creator_id: str
    members: list[str]
    created_week: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "name": self.name,
            "creator": self.creator_id,
            "members": list(self.members),
            "created_week": self.created_week,
        }


@dataclass
class CommsMessage:
    msg_id: str
    week: int
    channel_kind: ChannelKind
    channel_id: str
    sender_id: str
    recipients: tuple[str, ...]
    intent: str
    content: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "msg_id": self.msg_id,
            "week": self.week,
            "channel_kind": self.channel_kind.value,
            "channel_id": self.channel_id,
            "from": self.sender_id,
            "to": ",".join(self.recipients),
            "intent": self.intent,
            "message": self.content,
        }


class DiplomaticCommsHub:
    """四频道外交通信中枢（严格信息隔离，防止未授权城邦偷看私密小群或敌对阵营群）。"""

    def __init__(self, all_polis_ids: list[str], *, max_group_size: int = 5) -> None:
        self.all_polis_ids: set[str] = set(all_polis_ids)
        self.max_group_size = max(2, int(max_group_size))
        self.groups: dict[str, GroupChannel] = {}
        self.messages: list[CommsMessage] = []
        self._msg_seq = 0
        self._grp_seq = 0

    def _next_msg_id(self) -> str:
        self._msg_seq += 1
        return f"MSG-{self._msg_seq:05d}"

    def post_public(
        self,
        *,
        week: int,
        sender_id: str,
        content: str,
        intent: str = "announce",
    ) -> CommsMessage | None:
        text = str(content or "").strip()[:80]
        if sender_id not in self.all_polis_ids or not text:
            return None
        msg = CommsMessage(
            msg_id=self._next_msg_id(),
            week=week,
            channel_kind=ChannelKind.PUBLIC,
            channel_id="public",
            sender_id=sender_id,
            recipients=("ALL",),
            intent=str(intent or "announce")[:16],
            content=text,
        )
        self.messages.append(msg)
        return msg

    def post_faction(
        self,
        *,
        week: int,
        sender_id: str,
        faction_name: str,
        faction_members: list[str],
        content: str,
        intent: str = "ally",
    ) -> CommsMessage | None:
        text = str(content or "").strip()[:80]
        if sender_id not in faction_members or not faction_name or not text:
            return None
        others = tuple(sorted(m for m in faction_members if m != sender_id))
        if not others:
            return None
        msg = CommsMessage(
            msg_id=self._next_msg_id(),
            week=week,
            channel_kind=ChannelKind.FACTION,
            channel_id=faction_name,
            sender_id=sender_id,
            recipients=others,
            intent=str(intent or "ally")[:16],
            content=text,
        )
        self.messages.append(msg)
        return msg

    def create_group(
        self,
        *,
        week: int,
        creator_id: str,
        name: str,
        members: list[str],
    ) -> GroupChannel | None:
        """自由拉群（含创建者共 2~max_group_size 名城邦，允许跨阵营拉群）。"""
        if creator_id not in self.all_polis_ids:
            return None
        clean_members = sorted({creator_id} | {m for m in members if m in self.all_polis_ids})
        if len(clean_members) < 2:
            return None
        clean_members = clean_members[: self.max_group_size]
        # 若已有完全相同成员集合的活跃群，直接复用不重复建群
        for g in self.groups.values():
            if g.members == clean_members:
                return g
        self._grp_seq += 1
        gid = f"GRP-{self._grp_seq:03d}"
        grp = GroupChannel(
            group_id=gid,
            name=(str(name or "").strip()[:24] or f"密谈群{self._grp_seq}"),
            creator_id=creator_id,
            members=clean_members,
            created_week=week,
        )
        self.groups[gid] = grp
        return grp

    def post_group(
        self,
        *,
        week: int,
        sender_id: str,
        group_id: str,
        content: str,
        intent: str = "coord",
    ) -> CommsMessage | None:
        grp = self.groups.get(group_id)
        text = str(content or "").strip()[:80]
        if grp is None or sender_id not in grp.members or not text:
            return None
        others = tuple(m for m in grp.members if m != sender_id)
        msg = CommsMessage(
            msg_id=self._next_msg_id(),
            week=week,
            channel_kind=ChannelKind.GROUP,
            channel_id=group_id,
            sender_id=sender_id,
            recipients=others,
            intent=str(intent or "coord")[:16],
            content=text,
        )
        self.messages.append(msg)
        return msg

    def post_private(
        self,
        *,
        week: int,
        sender_id: str,
        to_id: str,
        content: str,
        intent: str = "neutral",
    ) -> CommsMessage | None:
        text = str(content or "").strip()[:80]
        if sender_id not in self.all_polis_ids or to_id not in self.all_polis_ids or sender_id == to_id or not text:
            return None
        pair = "::".join(sorted((sender_id, to_id)))
        msg = CommsMessage(
            msg_id=self._next_msg_id(),
            week=week,
            channel_kind=ChannelKind.PRIVATE,
            channel_id=pair,
            sender_id=sender_id,
            recipients=(to_id,),
            intent=str(intent or "neutral")[:16],
            content=text,
        )
        self.messages.append(msg)
        return msg

    def view_for(
        self,
        polis_id: str,
        *,
        faction_name: str | None = None,
        limit_each: int = 4,
    ) -> dict[str, Any]:
        """严格按可见性返回某城邦可见的四频道最新消息（紧凑低 Token 格式）。"""
        pub = [
            {"w": m.week, "from": m.sender_id, "intent": m.intent, "msg": m.content}
            for m in self.messages
            if m.channel_kind == ChannelKind.PUBLIC
        ][-limit_each:]

        fac = (
            [
                {"w": m.week, "from": m.sender_id, "msg": m.content}
                for m in self.messages
                if m.channel_kind == ChannelKind.FACTION and m.channel_id == faction_name
            ][-limit_each:]
            if faction_name
            else []
        )

        my_group_ids = {gid for gid, g in self.groups.items() if polis_id in g.members}
        grp_msgs = [
            {"w": m.week, "gid": m.channel_id, "from": m.sender_id, "msg": m.content}
            for m in self.messages
            if m.channel_kind == ChannelKind.GROUP and m.channel_id in my_group_ids
        ][-limit_each:]

        priv = [
            {"w": m.week, "from": m.sender_id, "intent": m.intent, "msg": m.content}
            for m in self.messages
            if m.channel_kind == ChannelKind.PRIVATE and polis_id in m.recipients
        ][-limit_each:]

        out: dict[str, Any] = {}
        if pub:
            out["public_board"] = pub
        if fac:
            out["faction_chat"] = fac
        if my_group_ids:
            out["my_groups"] = [self.groups[gid].to_dict() for gid in sorted(my_group_ids)]
        if grp_msgs:
            out["group_chat"] = grp_msgs
        if priv:
            out["private_inbox"] = priv
        return out

    def export_log_rows(self) -> list[dict[str, Any]]:
        """导出全量四频道通信记录（兼容 diplomacy_log.csv 与 Novel Studio）。"""
        return [
            {
                "week": m.week,
                "channel_kind": m.channel_kind.value,
                "channel_id": m.channel_id,
                "from": m.sender_id,
                "to": ",".join(m.recipients),
                "intent": m.intent,
                "message": m.content,
            }
            for m in self.messages
        ]

    def summary_stats(self) -> dict[str, int]:
        counts = {"public": 0, "faction": 0, "group": 0, "private": 0, "groups_created": len(self.groups)}
        for m in self.messages:
            counts[m.channel_kind.value] += 1
        return counts
