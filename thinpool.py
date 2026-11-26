"""可运行的薄置备块池。

只依赖 Python 3.11 标准库。核心概念：

* 卷偏移（logical block）与设备槽号（physical slot）独立；
* 未用保底承诺是只能由所属卷兑现的首写名额；
* 承诺在接受时就用健康的空闲槽做物理预留，因此普通尽力而为写不能挪用；
* 写回执、擦除回执均按幂等请求 ID 解释，状态可 JSON 持久化并在重启后恢复。
"""

from __future__ import annotations

import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterable

WRITE_OUTCOMES = ("stored", "unknown", "absent")
ERASE_OUTCOMES = ("done", "failed")

SLOT_FREE = "free"
SLOT_RESERVED = "reserved"
SLOT_WRITING = "writing"
SLOT_ALLOCATED = "allocated"
SLOT_ERASE_PENDING = "erase_pending"
SLOT_RETIRED = "retired"
SLOT_ERASE_FAILED = "erase_failed"


class ThinPoolError(ValueError):
    """所有可预期的薄池拒绝/状态错误。"""


class OperationRejected(ThinPoolError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "error": str(self), "details": self.details}


class NotFound(ThinPoolError):
    pass


class Conflict(ThinPoolError):
    pass


def _is_int(value: Any) -> bool:
    return type(value) is int


def _require_int(value: Any, name: str, minimum: int | None = None) -> int:
    if not _is_int(value):
        raise OperationRejected("invalid_integer", f"{name} 必须是整数")
    if minimum is not None and value < minimum:
        raise OperationRejected("out_of_range", f"{name} 不能小于 {minimum}")
    return value


class SyntheticBlockDevice:
    """带独立请求回执的本地合成块设备。

    设备只保存“介质上已结论的数据”和未结操作。unknown 不会提交数据；
    之后同一 request_id 的 stored/absent 可继续结算。
    """

    def __init__(self, slots: Iterable[int] = ()):
        self.slots = {int(s): {"present": True} for s in slots}
        self.blocks: dict[str, str] = {}
        self.write_ops: dict[str, dict[str, Any]] = {}
        self.erase_ops: dict[str, dict[str, Any]] = {}

    def has_slot(self, slot: int) -> bool:
        return int(slot) in self.slots

    def begin_write(self, request_id: str, slot: int, text: str) -> dict[str, Any]:
        slot = int(slot)
        if not self.has_slot(slot):
            raise NotFound(f"合成设备没有槽 {slot}")
        op = self.write_ops.get(request_id)
        if op:
            if op["slot"] != slot or op["text"] != text:
                raise Conflict(f"写请求 {request_id} 已存在但参数不一致")
            return op
        op = {"id": request_id, "slot": slot, "text": text, "status": "pending", "receipts": []}
        self.write_ops[request_id] = op
        return op

    def settle_write(self, request_id: str, outcome: str, at: int | None = None) -> dict[str, Any]:
        if outcome not in WRITE_OUTCOMES:
            raise OperationRejected("invalid_outcome", f"未知写回执结果 {outcome!r}")
        op = self.write_ops.get(request_id)
        if op is None:
            raise NotFound(f"合成设备找不到写请求 {request_id}")
        op["receipts"].append({"at": at, "outcome": outcome})
        if op["status"] in ("stored", "absent"):
            return {**op, "duplicate": True}
        if outcome == "unknown":
            op["status"] = "unknown"
        elif outcome == "stored":
            op["status"] = "stored"
            self.blocks[str(op["slot"])] = op["text"]
        elif outcome == "absent":
            op["status"] = "absent"
            self.blocks.pop(str(op["slot"]), None)
        return op

    def begin_erase(self, request_id: str, slot: int) -> dict[str, Any]:
        slot = int(slot)
        op = self.erase_ops.get(request_id)
        if op is None:
            op = {"id": request_id, "slots": {}, "receipts": []}
            self.erase_ops[request_id] = op
        op["slots"].setdefault(str(slot), {"slot": slot, "status": "pending",
                                           "receipts": []})
        return op

    def settle_erase(self, request_id: str, slot: int | str,
                     outcome: str | int | None = None, at: int | None = None
                     ) -> dict[str, Any]:
        # 兼容单槽旧调用 settle_erase(id, outcome, at)。
        if outcome is None and isinstance(slot, str) and slot in ERASE_OUTCOMES:
            outcome = slot
            slot = next(iter(self.erase_ops.get(request_id, {}).get("slots", {})), -1)
            slot = int(slot)
        if outcome not in ERASE_OUTCOMES:
            raise OperationRejected("invalid_outcome", f"未知擦除回执结果 {outcome!r}")
        op = self.erase_ops.get(request_id)
        if op is None:
            raise NotFound(f"合成设备找不到擦除请求 {request_id}")
        slot = int(slot)
        slot_op = op["slots"].get(str(slot))
        if slot_op is None:
            raise NotFound(f"合成设备擦除请求 {request_id} 不包含槽 {slot}")
        slot_op["receipts"].append({"at": at, "outcome": outcome})
        if slot_op["status"] in ("done", "failed"):
            return {**slot_op, "duplicate": True}
        slot_op["status"] = outcome
        op["receipts"].append({"at": at, "slot": slot, "outcome": outcome})
        if outcome == "done":
            self.blocks.pop(str(slot), None)
        return slot_op

    def read_media(self, slot: int) -> str | None:
        return self.blocks.get(str(int(slot)))

    def to_dict(self) -> dict[str, Any]:
        return {"slots": sorted(self.slots), "blocks": deepcopy(self.blocks),
                "write_ops": deepcopy(self.write_ops), "erase_ops": deepcopy(self.erase_ops)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SyntheticBlockDevice":
        dev = cls(data.get("slots", []))
        dev.blocks = deepcopy(data.get("blocks", {}))
        dev.write_ops = deepcopy(data.get("write_ops", {}))
        dev.erase_ops = deepcopy(data.get("erase_ops", {}))
        return dev


class ThinPool:
    def __init__(self, slots: Iterable[int] | None = None,
                 device: SyntheticBlockDevice | None = None):
        if slots is None and device is not None:
            slots = list(device.slots)
        slot_ids = sorted({int(s) for s in (slots or [])})
        self.device = device or SyntheticBlockDevice(slot_ids)
        self.slots: dict[int, dict[str, Any]] = {
            sid: {"id": sid, "state": SLOT_FREE, "owner": None, "credit_id": None,
                  "write_id": None, "erase_id": None, "erase_request": None,
                  "token": 0, "note": "空闲且未预留"}
            for sid in slot_ids
        }
        self.volumes: dict[str, dict[str, Any]] = {}
        self.credits: dict[str, dict[str, Any]] = {}
        self.writes: dict[str, dict[str, Any]] = {}
        self.erase_ops: dict[str, dict[str, Any]] = {}
        self.requests: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._credit_seq = 0
        self._volume_seq = 0

    # ---------- 持久化 ----------

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "slots": deepcopy(self.slots),
            "volumes": deepcopy(self.volumes),
            "credits": deepcopy(self.credits),
            "writes": deepcopy(self.writes),
            "erase_ops": deepcopy(self.erase_ops),
            "requests": deepcopy(self.requests),
            "events": deepcopy(self.events),
            "credit_seq": self._credit_seq,
            "volume_seq": self._volume_seq,
            "device": self.device.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ThinPool":
        device = SyntheticBlockDevice.from_dict(data.get("device", {"slots": []}))
        pool = cls(device=device)
        pool.slots = {int(k): deepcopy(v) for k, v in data.get("slots", {}).items()}
        # JSON 持久化后 mapping 的整数键可能变成字符串；统一转回 int。
        pool.volumes = {}
        for name, vol in deepcopy(data.get("volumes", {})).items():
            mappings = {}
            for key, mapping in vol.get("mappings", {}).items():
                mapping["off"] = int(mapping["off"])
                mappings[int(key)] = mapping
            vol["mappings"] = mappings
            pool.volumes[name] = vol
        pool.credits = deepcopy(data.get("credits", {}))
        pool.writes = deepcopy(data.get("writes", {}))
        pool.erase_ops = deepcopy(data.get("erase_ops", {}))
        pool.requests = deepcopy(data.get("requests", {}))
        pool.events = deepcopy(data.get("events", []))
        pool._credit_seq = int(data.get("credit_seq", 0))
        pool._volume_seq = int(data.get("volume_seq", 0))
        return pool

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(self.to_dict(), out, ensure_ascii=False, indent=2, sort_keys=True)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise

    @classmethod
    def load(cls, path: str | Path) -> "ThinPool":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def restart(self) -> "ThinPool":
        """模拟进程重启：序列化后完全重建内存对象。"""
        return self.from_dict(self.to_dict())

    # ---------- 通用辅助 ----------

    def _event(self, event_kind: str, **payload: Any) -> None:
        event = {"kind": event_kind, **deepcopy(payload)}
        self.events.append(event)

    def _check_request(self, request_id: str | None, kind: str,
                       signature: tuple[Any, ...]) -> dict[str, Any] | None:
        if request_id is None:
            return None
        old = self.requests.get(request_id)
        if old is not None:
            if old["kind"] != kind or old["signature"] != list(signature):
                raise Conflict(f"请求 ID {request_id} 已用于不同的 {old['kind']} 操作")
            # 已成功完成的请求幂等返回；之前被拒绝的请求没有 result，允许修正后重试。
            if old.get("result") is not None:
                return deepcopy(old["result"])
            return None
        self.requests[request_id] = {"kind": kind, "signature": list(signature), "result": None}
        return None

    def _finish_request(self, request_id: str | None, result: dict[str, Any]) -> dict[str, Any]:
        result = deepcopy(result)
        if request_id is not None and request_id in self.requests:
            self.requests[request_id]["result"] = result
        return result

    def _volume(self, name: str) -> dict[str, Any]:
        vol = self.volumes.get(name)
        if vol is None:
            raise NotFound(f"卷不存在: {name}")
        return vol

    def _slot(self, slot: int) -> dict[str, Any]:
        slot = int(slot)
        if slot not in self.slots:
            raise NotFound(f"槽 {slot} 不属于该池")
        return self.slots[slot]

    def _free_slot_ids(self) -> list[int]:
        return sorted(sid for sid, s in self.slots.items() if s["state"] == SLOT_FREE)

    def _unresolved_writes_on_slot(self, slot_id: int) -> list[dict[str, Any]]:
        # 已被 discard/resize 接管的请求由 erase_op 负责；即使写回执未到，
        # 只要 erase done 已归还槽，就不能再作为普通未结写阻塞新所有者。
        return sorted((w for w in self.writes.values()
                       if w.get("slot") == slot_id and not w.get("terminal")
                       and not w.get("detached_by")),
                      key=lambda w: (w.get("at") is None, w.get("at", 0), w["id"]))

    def _erase_status_for_slot(self, slot: dict[str, Any]) -> str | None:
        erase_id = slot.get("erase_id") or slot.get("erase_request")
        op = self.erase_ops.get(erase_id) if erase_id else None
        if not op:
            return None
        slots = op.get("slots", {})
        return slots.get(str(slot["id"]), slots.get(slot["id"]))

    def _try_return_erased_slot(self, slot_id: int) -> bool:
        """擦除 done 且该代所有被移除写请求均已有结论时，才真正归还槽。"""
        slot = self._slot(slot_id)
        erase_id = slot.get("erase_id") or slot.get("erase_request")
        if not erase_id or self._erase_status_for_slot(slot) != "done":
            return False
        pending = [w for w in self.writes.values()
                   if w.get("slot") == slot_id and w.get("detached_by")
                   and not w.get("terminal")]
        if pending:
            first = sorted(pending, key=lambda w: w["id"])[0]["id"]
            slot.update({"state": SLOT_WRITING, "write_id": first,
                         "waiting_for": "write_receipt",
                         "note": f"擦除 {erase_id} 已 done，但写回执 {first} 仍未结论；"
                                 "unknown/未回执期间继续占空间"})
            return False

        owner = slot.get("owner")
        slot.update({"state": SLOT_FREE, "owner": None, "write_id": None,
                     "erase_id": None, "erase_request": None, "credit_id": None,
                     "waiting_for": None,
                     "note": "擦除与写请求均已结论，槽位正式归还"})
        self._rebalance(preferred_volume=owner, preferred_slot=slot_id)
        return True

    def _new_credit_id(self) -> str:
        self._credit_seq += 1
        return f"credit-{self._credit_seq}"

    def _available_credits(self, volume: str | None = None) -> list[dict[str, Any]]:
        rows = [c for c in self.credits.values() if c["state"] == "available"]
        if volume is not None:
            rows = [c for c in rows if c["volume"] == volume]
        return sorted(rows, key=lambda c: c["seq"])

    def _unallocated_addresses(self, volume: str) -> int:
        vol = self._volume(volume)
        return int(vol["size"]) - len(vol["mappings"])

    def _credit_healthy_slot(self, credit: dict[str, Any]) -> dict[str, Any] | None:
        sid = credit.get("slot")
        if sid is None or sid not in self.slots:
            return None
        slot = self.slots[sid]
        if (slot["state"] == SLOT_RESERVED and slot["owner"] == credit["volume"]
                and slot.get("credit_id") == credit["id"]):
            return slot
        return None

    def _reserve_slot_for_credit(self, credit: dict[str, Any], slot_id: int) -> None:
        slot = self._slot(slot_id)
        if slot["state"] != SLOT_FREE:
            raise Conflict(f"槽 {slot_id} 状态为 {slot['state']}，不能预留")
        credit["slot"] = int(slot_id)
        slot.update({"state": SLOT_RESERVED, "owner": credit["volume"],
                    "credit_id": credit["id"], "note": f"为 {credit['volume']} 的未用承诺预留"})

    def _unbacked_credits(self, volume: str | None = None) -> list[dict[str, Any]]:
        rows = []
        for credit in self._available_credits(volume):
            if self._credit_healthy_slot(credit) is None:
                credit["slot"] = None
                rows.append(credit)
        return sorted(rows, key=lambda c: c["seq"])

    def _rebalance(self, preferred_volume: str | None = None,
                   preferred_slot: int | None = None) -> None:
        """用健康空闲槽先补已有缺口；不能把擦除中/退役槽重复计算。"""
        if preferred_slot is not None and preferred_slot in self.slots:
            slot = self.slots[preferred_slot]
            if slot["state"] == SLOT_FREE and preferred_volume is not None:
                for credit in self._unbacked_credits(preferred_volume):
                    self._reserve_slot_for_credit(credit, preferred_slot)
                    break

        for credit in self._unbacked_credits():
            free = self._free_slot_ids()
            if not free:
                break
            self._reserve_slot_for_credit(credit, free[0])

    def _gap(self, volume: str) -> int:
        return len(self._unbacked_credits(volume))

    def _detach_mapping(self, volume_name: str, off: int, erase_request: str,
                        at: int | None = None) -> list[int]:
        """把越界/删除映射移出可读视图，并把物理槽送入待擦除。"""
        vol = self._volume(volume_name)
        mapping = vol["mappings"].pop(int(off), None)
        if mapping is None:
            return []
        slot_id = mapping.get("slot")
        detached = [slot_id] if slot_id is not None else []
        mapping["visible"] = False
        mapping["removed_by"] = erase_request
        vol.setdefault("tombstones", []).append(deepcopy(mapping))

        if erase_request not in self.erase_ops:
            self.erase_ops[erase_request] = {
                "id": erase_request, "volume": volume_name, "slots": {}, "at": at,
                "keep_guarantee": None,
            }
        for sid in detached:
            slot = self._slot(sid)
            # 即使写回执仍 unknown，也立即独占为待擦除；擦除结论未确认前不可复用。
            slot.update({"state": SLOT_ERASE_PENDING, "owner": volume_name,
                         "erase_id": erase_request, "erase_request": erase_request,
                         "write_id": slot.get("write_id") or mapping.get("write_id"),
                         "credit_id": None,
                         "note": f"等待 {erase_request} 的擦除回执"})
            slot["token"] += 1
            self.erase_ops[erase_request]["slots"][str(sid)] = "pending"
            if self.device:
                self.device.begin_erase(erase_request, sid)

        attempt_id = mapping.get("write_id")
        attempt = self.writes.get(attempt_id) if attempt_id else None
        if attempt:
            attempt["detached_by"] = erase_request
        # 覆盖写会推进 latest_write_id；同一逻辑偏移上的所有未结/迟到回执都由
        # 同一个回收请求收口，避免旧请求在扩盘后复活映射。
        for candidate in self.writes.values():
            if (candidate.get("volume") == volume_name
                    and candidate.get("off") == off
                    and candidate.get("detached_by") is None):
                candidate["detached_by"] = erase_request
        return detached

    # ---------- 卷与承诺 ----------

    def create_volume(self, name: str, size: int, guarantee: int = 0,
                      at: int | None = None) -> dict[str, Any]:
        if not isinstance(name, str) or not name:
            raise OperationRejected("invalid_name", "卷名必须是非空字符串")
        if name in self.volumes:
            raise Conflict(f"卷已存在: {name}")
        size = _require_int(size, "size", 0)
        guarantee = _require_int(guarantee, "guarantee", 0)
        if guarantee > size:
            raise OperationRejected(
                "guarantee_exceeds_addresses",
                f"初始承诺 {guarantee} 超过可寻址块数 {size}",
                {"size": size, "guarantee": guarantee})
        # 任何健康空闲槽必须先补已有缺口，剩余槽才能为本次新申请背书。
        self._rebalance()
        free = self._free_slot_ids()
        if guarantee > len(free):
            raise OperationRejected(
                "insufficient_physical_capacity",
                f"无法同时满足现有承诺和新申请：需要 {guarantee} 个可预留槽，仅剩 {len(free)}",
                {"requested": guarantee, "allocatable_free": len(free)})

        self._volume_seq += 1
        self.volumes[name] = {"name": name, "size": size, "mappings": {},
                              "tombstones": [], "created_order": self._volume_seq}
        created = []
        for sid in free[:guarantee]:
            cid = self._new_credit_id()
            credit = {"id": cid, "seq": self._credit_seq, "volume": name,
                      "state": "available", "slot": None, "write_id": None,
                      "origin": "create"}
            self.credits[cid] = credit
            self._reserve_slot_for_credit(credit, sid)
            created.append(cid)
        result = {"ok": True, "volume": name, "size": size, "guarantee": guarantee,
                  "credit_ids": created}
        self._event("volume_created", **result, at=at)
        return result

    def change_guarantee(self, request_id: str, volume: str, delta: int,
                        at: int | None = None) -> dict[str, Any]:
        delta = _require_int(delta, "delta")
        cached = self._check_request(request_id, "guarantee", (volume, delta))
        if cached is not None:
            return cached
        self._volume(volume)
        if delta == 0:
            return self._finish_request(request_id, {"ok": True, "delta": 0})

        if delta > 0:
            unallocated = self._unallocated_addresses(volume)
            current = len(self._available_credits(volume))
            if current + delta > unallocated:
                raise OperationRejected(
                    "guarantee_exceeds_unallocated_addresses",
                    f"{volume} 接收后将有 {current + delta} 个未用承诺，但只有 "
                    f"{unallocated} 个未分配逻辑地址",
                    {"current": current, "requested": delta,
                     "unallocated_addresses": unallocated})
            self._rebalance()
            free = self._free_slot_ids()
            if delta > len(free):
                raise OperationRejected(
                    "insufficient_physical_capacity",
                    f"无法同时满足现有承诺和新申请：新增 {delta}，可预留空闲槽 {len(free)}",
                    {"requested": delta, "allocatable_free": len(free),
                     "gap": self._gap(volume)})
            ids = []
            for sid in free[:delta]:
                cid = self._new_credit_id()
                credit = {"id": cid, "seq": self._credit_seq, "volume": volume,
                          "state": "available", "slot": None, "write_id": request_id,
                          "origin": request_id}
                self.credits[cid] = credit
                self._reserve_slot_for_credit(credit, sid)
                ids.append(cid)
            result = {"ok": True, "id": request_id, "volume": volume, "delta": delta,
                      "credit_ids": ids}
        else:
            units = -delta
            available = self._available_credits(volume)
            if units > len(available):
                held = len([c for c in self.credits.values()
                            if c["volume"] == volume and c["state"] == "held"])
                raise OperationRejected(
                    "only_unused_commitments_can_be_revoked",
                    f"请求撤销 {units} 个未用承诺，但 {volume} 只有 {len(available)} 个未用；"
                    f"另有 {held} 个被未决写占用",
                    {"requested": units, "unused": len(available), "held_by_pending_writes": held})
            # 先撤销当前没有健康槽的承诺，再撤销预留槽，避免无意义地保留缺口。
            unbacked = self._unbacked_credits(volume)
            backed = [c for c in available if c not in unbacked]
            chosen = (unbacked + backed)[:units]
            released_slots = []
            for credit in chosen:
                sid = credit.get("slot")
                if sid is not None:
                    slot = self._slot(sid)
                    if slot.get("credit_id") == credit["id"]:
                        slot.update({"state": SLOT_FREE, "owner": None, "credit_id": None,
                                     "note": "承诺撤销后空闲"})
                        released_slots.append(sid)
                credit["state"] = "revoked"
                credit["revoked_by"] = request_id
            result = {"ok": True, "id": request_id, "volume": volume, "delta": delta,
                      "revoked": len(chosen), "released_slots": released_slots}
        self._event("guarantee_changed", **result, at=at)
        return self._finish_request(request_id, result)

    # 兼容更口语化的方法名。
    add_guarantee = lambda self, request_id, volume, units, at=None: \
        self.change_guarantee(request_id, volume, abs(int(units)), at)
    revoke_guarantee = lambda self, request_id, volume, units, at=None: \
        self.change_guarantee(request_id, volume, -abs(int(units)), at)

    def move_commitment(self, request_id: str, source: str, target: str, units: int,
                        at: int | None = None) -> dict[str, Any]:
        cached = self._check_request(request_id, "move", (source, target, units))
        if cached is not None:
            return cached
        if source == target:
            raise OperationRejected("same_volume", "移交的源卷和目标卷不能相同")
        self._volume(source)
        self._volume(target)
        units = _require_int(units, "units", 1)
        available = self._available_credits(source)
        if units > len(available):
            held = len([c for c in self.credits.values()
                        if c["volume"] == source and c["state"] == "held"])
            raise OperationRejected(
                "source_has_insufficient_unused_commitments",
                f"源卷 {source} 只有 {len(available)} 个可移交未用承诺；"
                f"{held} 个已被未决写占用，不能移走",
                {"requested": units, "unused": len(available), "held": held})

        target_unallocated = self._unallocated_addresses(target)
        target_current = len(self._available_credits(target))
        if target_current + units > target_unallocated:
            raise OperationRejected(
                "recipient_would_exceed_unallocated_addresses",
                f"接收方 {target} 现有 {target_current}，移交 {units} 后为 "
                f"{target_current + units}，超过其 {target_unallocated} 个未分配逻辑地址",
                {"current": target_current, "units": units,
                 "unallocated_addresses": target_unallocated})

        chosen = available[:units]
        moved_slots = []
        for credit in chosen:
            credit["volume"] = target
            if credit.get("slot") is not None:
                slot = self._slot(credit["slot"])
                if slot.get("credit_id") == credit["id"]:
                    slot["owner"] = target
                    moved_slots.append(slot["id"])
        self._rebalance()
        result = {"ok": True, "id": request_id, "from": source, "to": target,
                  "units": units, "credit_ids": [c["id"] for c in chosen],
                  "moved_reserved_slots": moved_slots}
        self._event("commitment_moved", **result, at=at)
        return self._finish_request(request_id, result)

    # ---------- 扩缩容 ----------

    def resize_volume(self, request_id: str, volume: str, size: int,
                      at: int | None = None) -> dict[str, Any]:
        cached = self._check_request(request_id, "resize", (volume, size))
        if cached is not None:
            return cached
        vol = self._volume(volume)
        size = _require_int(size, "size", 0)
        old_size = int(vol["size"])
        removed_slots: list[int] = []
        removed_offsets: list[int] = []

        if size < old_size:
            for off in sorted(list(vol["mappings"].keys()), reverse=True):
                if off >= size:
                    removed_offsets.append(off)
                    removed_slots.extend(self._detach_mapping(volume, off, request_id, at))

        vol["size"] = size

        # 缩盘后，未用承诺不能超过剩余合法未分配地址。先把因越界写失效而释放的
        # held 承诺转为 available，再统一截断无法兑现的名额。
        for credit in sorted(self.credits.values(), key=lambda c: c["seq"]):
            if (credit["volume"] == volume and credit["state"] == "held"
                    and credit.get("write_id") in {w for w in self.writes
                                                   if self.writes[w].get("detached_by") == request_id}):
                credit["state"] = "available"
                credit["write_id"] = None
                credit["slot"] = None

        unallocated = self._unallocated_addresses(volume)
        available = self._available_credits(volume)
        excess = max(0, len(available) - unallocated)
        revoked = []
        if excess:
            unbacked = self._unbacked_credits(volume)
            chosen = (unbacked + [c for c in available if c not in unbacked])[:excess]
            for credit in chosen:
                sid = credit.get("slot")
                if sid is not None and sid in self.slots:
                    slot = self.slots[sid]
                    if slot.get("credit_id") == credit["id"]:
                        slot.update({"state": SLOT_FREE, "owner": None, "credit_id": None,
                                     "note": "缩盘后承诺无合法偏移，解除"})
                credit["state"] = "released_by_resize"
                credit["released_by"] = request_id
                revoked.append(credit["id"])

        self._rebalance(preferred_volume=volume)
        result = {"ok": True, "id": request_id, "volume": volume,
                  "old_size": old_size, "size": size,
                  "removed_offsets": sorted(removed_offsets),
                  "erase_slots": sorted(removed_slots),
                  "released_commitments": revoked}
        self._event("volume_resized", **result, at=at)
        return self._finish_request(request_id, result)

    # ---------- 写与读 ----------

    def write(self, write_id: str, volume: str, off: int, text: str,
              at: int | None = None) -> dict[str, Any]:
        if not isinstance(write_id, str) or not write_id:
            raise OperationRejected("invalid_id", "write id 必须是非空字符串")
        if write_id in self.writes:
            old = self.writes[write_id]
            if (old["volume"], old["off"], old["text"]) != (volume, int(off), text):
                raise Conflict(f"写 ID {write_id} 已用于不同请求")
            return {"ok": True, "id": write_id, "duplicate": True, "slot": old.get("slot")}

        vol = self._volume(volume)
        off = _require_int(off, "off", 0)
        if off >= vol["size"]:
            raise OperationRejected(
                "offset_beyond_volume_boundary",
                f"{volume} 的大小为 {vol['size']}，不能写偏移 {off}",
                {"size": vol["size"], "off": off})
        if not isinstance(text, str):
            raise OperationRejected("invalid_text", "text 必须是字符串")

        self._rebalance()
        mapping = vol["mappings"].get(off)
        credit = None
        protected = False

        if mapping is not None:
            if mapping.get("state") != SLOT_ALLOCATED and mapping.get("text") is None:
                raise OperationRejected(
                    "first_write_not_concluded",
                    f"{volume}:{off} 的首写 {mapping.get('latest_write_id')} 尚无 stored "
                    "结论；请等待回执后再覆盖，不明回执仍占空间",
                    {"pending_write_id": mapping.get("latest_write_id")})
            # 已有分配（包括已确认数据上的覆盖写在途）的覆盖写继续使用原槽，不消耗新容量。
            slot_id = int(mapping["slot"])
            kind = "overwrite"
            version = int(mapping.get("version", 1)) + 1
        else:
            kind = "first_write"
            version = 1
            credit = next(iter(self._available_credits(volume)), None)
            if credit is not None:
                slot = self._credit_healthy_slot(credit)
                if slot is None:
                    free = self._free_slot_ids()
                    if not free:
                        raise OperationRejected(
                            "committed_guarantee_currently_has_no_block",
                            f"{volume} 有承诺但当前存在缺口，没有真实可分配块兑现首写",
                            {"gap": self._gap(volume)})
                    self._reserve_slot_for_credit(credit, free[0])
                    slot = self._credit_healthy_slot(credit)
                slot_id = slot["id"]
                protected = True
                credit["state"] = "held"
                credit["write_id"] = write_id
            else:
                free = self._free_slot_ids()
                if not free:
                    gap_total = sum(self._gap(v) for v in self.volumes)
                    code = ("unprotected_write_stopped_for_guarantee_gap" if gap_total
                            else "no_allocatable_block")
                    raise OperationRejected(
                        code,
                        "没有未预留真实块；尽力而为首写必须给所有未用承诺保留容量",
                        {"guarantee_gap": gap_total,
                         "reserved_slots": [s for s, x in self.slots.items()
                                            if x["state"] == SLOT_RESERVED]})
                slot_id = free[0]
                slot = self._slot(slot_id)
                slot.update({"state": SLOT_WRITING, "owner": volume, "write_id": write_id,
                             "note": "尽力而为首写执行中"})

        slot = self._slot(slot_id)
        if protected:
            slot.update({"state": SLOT_WRITING, "owner": volume, "write_id": write_id,
                         "credit_id": credit["id"], "note": "受保护首写执行中"})
        elif mapping is not None:
            slot.update({"write_id": write_id, "owner": volume})

        generation = int(vol.get("generation", 0)) + 1
        vol["generation"] = generation
        attempt = {
            "id": write_id, "volume": volume, "off": off, "text": text,
            "slot": slot_id, "kind": kind, "protected": protected,
            "credit_id": credit["id"] if credit else None,
            "status": "pending", "terminal": False, "generation": generation,
            "version": version, "at": at, "receipts": [], "detached_by": None,
        }
        self.writes[write_id] = attempt

        if mapping is None:
            vol["mappings"][off] = {
                "off": off, "slot": slot_id, "write_id": write_id,
                "latest_write_id": write_id, "first_write_id": write_id,
                "generation": generation,
                "version": version, "state": "writing", "text": None,
                "credit_id": credit["id"] if credit else None,
            }
        else:
            mapping["latest_write_id"] = write_id
            mapping["write_id"] = write_id
            mapping["generation"] = generation
            mapping["version"] = version
            mapping["pending_write_id"] = write_id

        slot["write_id"] = write_id
        if self.device:
            self.device.begin_write(write_id, slot_id, text)
        result = {"ok": True, "id": write_id, "volume": volume, "off": off,
                  "slot": slot_id, "kind": kind, "protected": protected}
        self._event("write_submitted", **result, at=at)
        return result

    def read(self, volume: str, off: int) -> str | None:
        result = self.read_detail(volume, off)
        return result.get("text")

    def read_detail(self, volume: str, off: int) -> dict[str, Any]:
        vol = self._volume(volume)
        off = _require_int(off, "off", 0)
        if off >= vol["size"]:
            raise OperationRejected("offset_beyond_volume_boundary",
                                    f"读取偏移 {off} 超出 {volume} 大小 {vol['size']}")
        mapping = vol["mappings"].get(off)
        if mapping is None:
            return {"ok": True, "volume": volume, "off": off, "text": None,
                    "state": "empty", "explanation": "未分配或边界变更后重新扩出的范围为空"}
        if mapping.get("state") != SLOT_ALLOCATED and mapping.get("text") is None:
            return {"ok": True, "volume": volume, "off": off, "text": None,
                    "state": "writing", "write_id": mapping.get("latest_write_id"),
                    "explanation": "首写尚无 stored 回执"}
        return {"ok": True, "volume": volume, "off": off, "text": mapping.get("text"),
                "state": "stored", "slot": mapping.get("slot")}

    def ack_write(self, write_id: str, slot: int, outcome: str,
                  at: int | None = None) -> dict[str, Any]:
        if outcome not in WRITE_OUTCOMES:
            raise OperationRejected("invalid_outcome", f"未知 write_ack outcome={outcome!r}")
        attempt = self.writes.get(write_id)
        if attempt is None:
            raise NotFound(f"找不到写请求 {write_id}；重启后也应保留原请求 ID")
        slot = _require_int(slot, "slot")
        reported_slot = slot

        # 允许设备在首次回执中给出实际槽号；若与预占槽不同且报告槽仍空闲，安全改绑。
        if attempt["slot"] is None:
            attempt["slot"] = reported_slot
        elif reported_slot != attempt["slot"]:
            new_slot = self.slots.get(reported_slot)
            old_slot = self.slots.get(attempt["slot"])
            if new_slot is not None and new_slot["state"] == SLOT_FREE:
                if old_slot is not None and old_slot.get("write_id") == write_id:
                    old_slot.update({"state": SLOT_FREE, "write_id": None,
                                     "owner": None, "credit_id": None,
                                     "note": "设备改报实际槽，原预占槽释放"})
                attempt["slot"] = reported_slot
                if attempt["credit_id"]:
                    credit = self.credits[attempt["credit_id"]]
                    credit["slot"] = reported_slot
                new_slot.update({"state": SLOT_WRITING, "owner": attempt["volume"],
                                 "write_id": write_id, "credit_id": attempt.get("credit_id"),
                                 "note": "按介质回执绑定写槽"})
            else:
                raise Conflict(f"写 {write_id} 原排定槽 {attempt['slot']}，回执槽 "
                               f"{reported_slot} 不可用或已被占用")

        if self.device:
            try:
                self.device.settle_write(write_id, outcome, at)
            except NotFound:
                self.device.begin_write(write_id, reported_slot, attempt["text"])
                self.device.settle_write(write_id, outcome, at)

        attempt["receipts"].append({"at": at, "slot": reported_slot, "outcome": outcome})
        duplicate = bool(attempt.get("terminal"))
        if duplicate:
            return {"ok": True, "id": write_id, "duplicate": True,
                    "stored_outcome": attempt["status"], "requested_outcome": outcome}

        slot_state = self._slot(reported_slot)
        vol = self.volumes.get(attempt["volume"])
        mapping = vol["mappings"].get(attempt["off"]) if vol else None
        is_current = bool(
            mapping and mapping.get("generation") == attempt.get("generation")
            and mapping.get("latest_write_id") == write_id
        )

        if outcome == "unknown":
            attempt["status"] = "unknown"
            if slot_state.get("state") == SLOT_ERASE_PENDING and slot_state.get("erase_id"):
                slot_state["note"] = "旧写仍不明，但映射已移除；槽位留在回收流程中"
            elif attempt.get("detached_by") or slot_state.get("erase_id"):
                # 擦除可能已经失败/完成；不要覆盖失败状态或已复用槽。
                pass
            elif slot_state.get("state") in (SLOT_FREE, SLOT_RESERVED) and not is_current:
                # 更晚的结论/擦除已经处理过该代请求；迟到 unknown 不得从新所有者手中抢槽。
                pass
            elif not is_current and slot_state.get("write_id") != write_id:
                # 旧覆盖写的 unknown 不能把已由更新请求持有的 allocated/writing 槽降级。
                pass
            else:
                slot_update = {"state": SLOT_WRITING,
                               "note": "回执不明，槽位继续占用，等待后续结论"}
                # 旧请求的迟到 unknown 不能把槽所有者从更新的覆盖写改回去。
                if slot_state.get("write_id") in (None, write_id) or is_current:
                    slot_update["write_id"] = write_id
                slot_state.update(slot_update)
            return {"ok": True, "id": write_id, "status": "unknown", "slot": reported_slot}

        attempt["status"] = outcome
        attempt["terminal"] = True

        detached = bool(attempt.get("detached_by")) or bool(slot_state.get("erase_id"))
        active_erase = slot_state.get("erase_id") if slot_state.get("state") == SLOT_ERASE_PENDING else None
        erase_status = self._erase_status_for_slot(slot_state)

        if outcome == "stored":
            if is_current and not detached:
                mapping.update({"state": SLOT_ALLOCATED, "text": attempt["text"],
                                "slot": reported_slot, "pending_write_id": None})
                slot_state.update({"state": SLOT_ALLOCATED, "write_id": write_id,
                                   "waiting_for": None,
                                   "note": "已存储并映射到可读视图"})
                credit_id = mapping.get("credit_id") or attempt.get("credit_id")
                credit = self.credits.get(credit_id) if credit_id else None
                if credit and credit["state"] == "held":
                    # 确认生效的受保护首写消耗名额；覆盖写不会重复消耗。
                    credit.update({"state": "consumed", "consumed_at": at})
                    slot_state["credit_id"] = None
            elif detached or slot_state.get("erase_id"):
                # 晚到/重复旧写回执绝不重新挂回可读映射。擦除仍在途则继续待擦除；
                # 若擦除已 done 且本写是最后未结回执，现在才能正式归还槽。
                if erase_status == "done":
                    self._try_return_erased_slot(reported_slot)
                elif slot_state.get("erase_id"):
                    slot_state["state"] = SLOT_ERASE_PENDING
                    slot_state["note"] = "旧写晚到且已越界/删除；数据不得复活，等待擦除回执"
            elif (not detached and slot_state.get("write_id") == write_id
                  and slot_state.get("state") == SLOT_WRITING):
                slot_state.update({"state": SLOT_ALLOCATED,
                                   "note": "旧写已结论，但不属于最新可读写"})
            return {"ok": True, "id": write_id, "status": "stored",
                    "visible": bool(is_current and not detached), "slot": reported_slot}

        # outcome == absent：结论为未写成。
        is_overwrite = attempt.get("kind") == "overwrite"
        had_committed_data = bool(mapping and mapping.get("state") == SLOT_ALLOCATED
                                  and mapping.get("text") is not None)
        if is_current and is_overwrite and had_committed_data:
            # 覆盖写失败不应夺走原已分配位置；旧数据和原容量继续可读。
            mapping["pending_write_id"] = None
            slot_state.update({"state": SLOT_ALLOCATED,
                               "note": "覆盖写结论 absent，保留原已确认数据"})
            return {"ok": True, "id": write_id, "status": "absent",
                    "retained_previous_data": True, "slot": reported_slot}

        credit_id = mapping.get("credit_id") if mapping else attempt.get("credit_id")
        credit = self.credits.get(credit_id) if credit_id else None
        other_unresolved = self._unresolved_writes_on_slot(reported_slot)
        if detached or slot_state.get("erase_id"):
            # 已被删除/缩盘接管。擦除仍在途时保持 erase_pending；擦除已 done 时，
            # 只有本写结论补齐最后一个回执后才由 helper 归还。
            if erase_status == "done":
                self._try_return_erased_slot(reported_slot)
            elif slot_state.get("erase_id"):
                slot_state["state"] = SLOT_ERASE_PENDING
        elif other_unresolved:
            # 同一槽上还有 unknown/未回执请求；不能因另一次 absent 就把空间或许诺放行。
            next_write = other_unresolved[0]["id"]
            slot_state.update({"state": SLOT_WRITING, "write_id": next_write,
                               "note": f"{write_id} 结论 absent，但 {next_write} 等回执仍未结清"})
            if credit and credit["state"] == "held":
                credit["write_id"] = next_write
            return {"ok": True, "id": write_id, "status": "absent",
                    "awaiting_other_receipts": [w["id"] for w in other_unresolved],
                    "slot": reported_slot}
        elif is_current and credit and credit["state"] == "held":
            credit.update({"state": "available", "write_id": None,
                           "slot": reported_slot})
            slot_state.update({"state": SLOT_RESERVED, "owner": attempt["volume"],
                               "credit_id": credit["id"], "write_id": None,
                               "note": "首写结论 absent，承诺仍有效并继续由该健康槽背书"})
        elif is_current and attempt.get("kind") == "first_write":
            slot_state.update({"state": SLOT_FREE, "owner": None, "write_id": None,
                               "credit_id": None, "note": "介质确认首写未写成，槽可复用"})
        else:
            # 非当前旧请求的 absent 绝不释放槽：槽可能属于更新的覆盖写、已确认映射
            # 或擦除后重新分配的新所有者。当前请求的资源处置已在上面的分支完成。
            pass
        if is_current and mapping and not had_committed_data and not other_unresolved:
            vol["mappings"].pop(attempt["off"], None)
        return {"ok": True, "id": write_id, "status": "absent", "slot": reported_slot}

    # ---------- 删除与擦除 ----------

    def discard(self, request_id: str, volume: str, off: int,
                keep_guarantee: bool, at: int | None = None) -> dict[str, Any]:
        cached = self._check_request(
            request_id, "discard", (volume, off, bool(keep_guarantee)))
        if cached is not None:
            return cached
        if not isinstance(keep_guarantee, bool):
            raise OperationRejected("invalid_keep_guarantee", "keep_guarantee 必须是布尔值")
        self._volume(volume)
        off = _require_int(off, "off", 0)

        mapping = self.volumes[volume]["mappings"].get(off)
        held_credit_id = None
        if mapping:
            credit_id = mapping.get("credit_id")
            credit = self.credits.get(credit_id) if credit_id else None
            if credit and credit["state"] == "held":
                held_credit_id = credit["id"]
            else:
                wid = mapping.get("latest_write_id") or mapping.get("write_id")
                attempt = self.writes.get(wid) if wid else None
                if attempt and attempt.get("credit_id"):
                    credit = self.credits.get(attempt["credit_id"])
                    if credit and credit["state"] == "held":
                        held_credit_id = credit["id"]

        slots = self._detach_mapping(volume, off, request_id, at)
        if request_id in self.erase_ops:
            self.erase_ops[request_id]["keep_guarantee"] = keep_guarantee

        if keep_guarantee:
            if held_credit_id:
                credit = self.credits[held_credit_id]
                credit.update({"state": "available", "write_id": None, "slot": None})
            else:
                cid = self._new_credit_id()
                credit = {"id": cid, "seq": self._credit_seq, "volume": volume,
                          "state": "available", "slot": None, "write_id": None,
                          "origin": f"keep:{request_id}"}
                self.credits[cid] = credit
        elif held_credit_id:
            self.credits[held_credit_id].update({"state": "revoked_by_discard",
                                                  "revoked_by": request_id})

        self._rebalance(preferred_volume=volume)
        result = {"ok": True, "id": request_id, "volume": volume, "off": off,
                  "keep_guarantee": keep_guarantee, "erase_slots": slots}
        self._event("discarded", **result, at=at)
        return self._finish_request(request_id, result)

    def ack_erase(self, request_id: str, slot: int, outcome: str,
                  at: int | None = None) -> dict[str, Any]:
        if outcome not in ERASE_OUTCOMES:
            raise OperationRejected("invalid_outcome", f"未知 erase_ack outcome={outcome!r}")
        op = self.erase_ops.get(request_id)
        if op is None:
            raise NotFound(f"找不到擦除请求 {request_id}")
        slot = _require_int(slot, "slot")
        key = str(slot)
        if key not in op["slots"]:
            # 兼容槽号以 int 存储的旧内存状态。
            if slot not in op["slots"]:
                raise Conflict(f"擦除请求 {request_id} 不包含槽 {slot}")
            key = slot

        if self.device:
            try:
                self.device.settle_erase(request_id, slot, outcome, at)
            except NotFound:
                pass
        previous = op["slots"].get(key)
        op["slots"][key] = outcome
        slot_state = self.slots.get(slot)
        owner = slot_state.get("owner") if slot_state else op.get("volume")

        if previous in ("done", "failed"):
            return {"ok": True, "id": request_id, "slot": slot,
                    "duplicate": True, "status": previous}

        if outcome == "failed":
            if slot_state and slot_state.get("erase_id") == request_id:
                slot_state.update({"state": SLOT_ERASE_FAILED,
                                   "note": "擦除失败，槽位仍不可复用，可重试擦除"})
            return {"ok": True, "id": request_id, "slot": slot, "status": "failed"}

        # done：擦除已确认，但若原首写仍 unknown/未结论，槽继续占用；
        # 只有槽仍属于这一代擦除请求时才处理，防止迟到回执释放已复用槽。
        waiting_write = False
        if slot_state and slot_state.get("erase_id") == request_id:
            returned = self._try_return_erased_slot(slot)
            waiting_write = (not returned and slot_state.get("state") == SLOT_WRITING)
        return {"ok": True, "id": request_id, "slot": slot, "status": "done",
                "waiting_for_write_receipt": waiting_write}

    def retry_erase(self, request_id: str, slot: int) -> dict[str, Any]:
        op = self.erase_ops.get(request_id)
        if not op or str(slot) not in op["slots"]:
            raise NotFound(f"找不到 {request_id} 的槽 {slot} 擦除操作")
        slot_state = self._slot(slot)
        slot_state.update({"state": SLOT_ERASE_PENDING, "erase_id": request_id,
                           "note": "重试擦除，等待回执"})
        op["slots"][str(slot)] = "pending"
        if self.device:
            self.device.begin_erase(request_id, slot)
        return {"ok": True, "id": request_id, "slot": slot, "status": "pending"}

    # ---------- 退役 ----------

    def retire_slot(self, slot: int, reason: str | None = None,
                    at: int | None = None) -> dict[str, Any]:
        slot_id = _require_int(slot, "slot")
        slot_state = self._slot(slot_id)
        old_state = slot_state["state"]
        owner = slot_state.get("owner")
        credit_id = slot_state.get("credit_id")
        if old_state == SLOT_RETIRED:
            return {"ok": True, "slot": slot_id, "duplicate": True}

        slot_state.update({"state": SLOT_RETIRED, "note": reason or "设备通报永久退役",
                          "retired_from_state": old_state})
        if credit_id and credit_id in self.credits:
            credit = self.credits[credit_id]
            if credit["state"] == "available":
                credit["slot"] = None
        # 退役槽不能再为任何承诺背书；尝试用其它健康空闲槽立即补缺口。
        self._rebalance()
        result = {"ok": True, "slot": slot_id, "previous_state": old_state,
                  "owner": owner, "guarantee_gap_after":
                      {name: self._gap(name) for name in self.volumes}}
        self._event("slot_retired", **result, at=at)
        return result

    # ---------- 控制台 ----------

    def inspect_volume(self, name: str) -> dict[str, Any]:
        self._volume(name)
        self._rebalance()
        vol = self.volumes[name]
        available = self._available_credits(name)
        held = [c for c in self.credits.values()
                if c["volume"] == name and c["state"] == "held"]
        reserved_slots = sorted(sid for sid, s in self.slots.items()
                                if s["state"] == SLOT_RESERVED and s.get("owner") == name)
        erase_slots = sorted(sid for sid, s in self.slots.items()
                             if s["state"] == SLOT_ERASE_PENDING and s.get("owner") == name)
        failed_erase_slots = sorted(sid for sid, s in self.slots.items()
                                    if s["state"] == SLOT_ERASE_FAILED and s.get("owner") == name)
        writing_slots = sorted(sid for sid, s in self.slots.items()
                               if s["state"] == SLOT_WRITING and s.get("owner") == name)
        waiting_write_slots = sorted(sid for sid in writing_slots
                                     if self.slots[sid].get("waiting_for") == "write_receipt")
        unresolved_writes = [w for w in self.writes.values()
                             if w["volume"] == name and not w.get("terminal")]
        gap = self._gap(name)
        unallocated = self._unallocated_addresses(name)
        free_unreserved = self._free_slot_ids()
        return {
            "volume": name,
            "size": vol["size"],
            "unallocated_addresses": unallocated,
            "mapped_addresses": len(vol["mappings"]),
            # “已预留”给出当前健康物理预留数；unused_guarantees 是承诺名额总数。
            "reserved": len(reserved_slots),
            "reserved_slots": reserved_slots,
            "unused_guarantees": len(available),
            "guarantee": len(available),
            "guarantees": len(available),
            "reserved_commitments": len(available),
            "committed_unused": len(available),
            "reserved_blocks": len(reserved_slots),
            "backed_commitments": len(reserved_slots),
            "held_guarantees": len(held),
            "in_flight": len(unresolved_writes),
            "in_progress": len(unresolved_writes),
            "executing": len(unresolved_writes),
            "writing_slots": writing_slots,
            "erase_done_waiting_write_slots": waiting_write_slots,
            "waiting_for_write_receipt_slots": waiting_write_slots,
            "erase_pending": len(erase_slots),
            "erasing": len(erase_slots),
            "pending_erase": len(erase_slots),
            "erase_pending_count": len(erase_slots),
            "erase_pending_slots": erase_slots,
            "pending_erase_slots": erase_slots,
            "erase_failed_slots": failed_erase_slots,
            "gap": gap,
            "shortfall": gap,
            "shortage": gap,
            "deficit": gap,
            "unfulfillable_commitments": gap,
            "best_effort_write_allowed": len(free_unreserved) > 0,
            "scheduler_class": "committed" if len(available) + len(held) > 0 else "best_effort",
            "ordinary_allocatable_slots": free_unreserved,
            # 中文别名，方便控制台/演练输出直接阅读。
            "已预留": len(reserved_slots),
            "未用承诺": len(available),
            "执行中": len(unresolved_writes),
            "待擦除": len(erase_slots),
            "缺口": gap,
        }

    def inspect(self, volume: str | None = None) -> dict[str, Any]:
        if volume is not None:
            return self.inspect_volume(volume)
        self._rebalance()
        states: dict[str, list[int]] = {}
        for sid, slot in sorted(self.slots.items()):
            states.setdefault(slot["state"], []).append(sid)

        gap_by_volume = {name: self._gap(name) for name in self.volumes}
        details = []
        for sid, slot in sorted(self.slots.items()):
            reason = self._slot_reason(slot)
            details.append({"slot": sid, "state": slot["state"], "owner": slot.get("owner"),
                            "reason": reason, "temporarily_unavailable":
                            slot["state"] not in (SLOT_FREE, SLOT_RESERVED, SLOT_ALLOCATED)})
        free = states.get(SLOT_FREE, [])
        reserved = states.get(SLOT_RESERVED, [])
        return {
            "ok": True,
            "pool": {
                "total_slots": len(self.slots),
                "slots": sorted(self.slots),
                "free": free,
                "unreserved_free": free,
                "allocatable_for_best_effort": free,
                "media_free": sorted(free + reserved),
                "reserved_slots": reserved,
                "writing_slots": states.get(SLOT_WRITING, []),
                "erase_done_waiting_write_slots": [
                    sid for sid in states.get(SLOT_WRITING, [])
                    if self.slots[sid].get("waiting_for") == "write_receipt"
                ],
                "allocated_slots": states.get(SLOT_ALLOCATED, []),
                "erase_pending_slots": states.get(SLOT_ERASE_PENDING, []),
                "erasing_slots": states.get(SLOT_ERASE_PENDING, []),
                "pending_erase_slots": states.get(SLOT_ERASE_PENDING, []),
                "erase_failed_slots": states.get(SLOT_ERASE_FAILED, []),
                "retired_slots": states.get(SLOT_RETIRED, []),
                "guarantee_gap": sum(gap_by_volume.values()),
                "gap": sum(gap_by_volume.values()),
                "shortage": sum(gap_by_volume.values()),
                "deficit": sum(gap_by_volume.values()),
                "gap_by_volume": gap_by_volume,
                "unprotected_writes_blocked": len(free) == 0,
                "slot_details": details,
            },
            "volumes": {name: self.inspect_volume(name) for name in self.volumes},
            # 中文控制台摘要。
            "控制台": {
                "可用普通空闲槽": free,
                "已预留槽": reserved,
                "执行中槽": states.get(SLOT_WRITING, []),
                "待擦除槽": states.get(SLOT_ERASE_PENDING, []),
                "退役槽": states.get(SLOT_RETIRED, []),
                "总缺口": sum(gap_by_volume.values()),
                "各卷缺口": gap_by_volume,
            },
        }

    def _slot_reason(self, slot: dict[str, Any]) -> str:
        state = slot["state"]
        if state == SLOT_FREE:
            return "真实空闲，可承接尽力而为首写或新承诺"
        if state == SLOT_RESERVED:
            return f"已为卷 {slot.get('owner')} 的保底承诺预留，其他卷不能挪用"
        if state == SLOT_WRITING:
            wid = slot.get("write_id")
            attempt = self.writes.get(wid or "")
            status = attempt.get("status") if attempt else "unknown"
            return f"写请求 {wid} 状态 {status}；不明回执也继续占用"
        if state == SLOT_ALLOCATED:
            return f"已分配给 {slot.get('owner')}，覆盖写可复用原容量"
        if state == SLOT_ERASE_PENDING:
            return f"等待擦除请求 {slot.get('erase_id')} 的 done 回执，确认前不能复用"
        if state == SLOT_ERASE_FAILED:
            return "擦除失败，仍不可复用；需要重试并等待 done"
        if state == SLOT_RETIRED:
            return "设备通报永久退役"
        return slot.get("note", state)


# 常见命名别名，便于不同测试/调用习惯。
ThinProvisioningPool = ThinPool
ThinProvisionedPool = ThinPool
ThinProvisioner = ThinPool
ThinPoolSimulator = ThinPool
BlockPool = ThinPool
Pool = ThinPool

# 常见动词/命名别名。
ThinPool.cancel_guarantee = ThinPool.revoke_guarantee
ThinPool.remove_guarantee = ThinPool.revoke_guarantee
ThinPool.transfer_commitment = ThinPool.move_commitment
ThinPool.move_guarantee = ThinPool.move_commitment
ThinPool.add_volume = ThinPool.create_volume
ThinPool.ack_write_receipt = ThinPool.ack_write
ThinPool.write_ack = ThinPool.ack_write
ThinPool.ack_erase_receipt = ThinPool.ack_erase
ThinPool.erase_ack = ThinPool.ack_erase
ThinPool.inspect_pool = ThinPool.inspect
ThinPool.status = ThinPool.inspect
ThinPool.volume_status = ThinPool.inspect_volume
ThinPool.read_block = ThinPool.read
ThinPool.write_block = ThinPool.write


if __name__ == "__main__":
    from scenario_runner import main

    raise SystemExit(main())
