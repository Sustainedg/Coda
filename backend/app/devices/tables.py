"""设备域的数据表。

「设备」= 一台**执行端**：对话与它强绑定，这一轮就真的跑在它上面
（方案 07「新建会话先选设备」，见 ``demo/device-entry-design``）。

表结构刻意与对话域（``Conversation`` / ``Message``）分开：

* 设备是**执行资源**（谁在哪台机器上干活），对话是**会话**；
* 设备可以被多条对话引用，对话换设备时只改引用关系，不搬历史。

外键一律用字符串表名声明，因此本模块不 import ``app.models`` 的实体类，
避免与 ``db.init_db`` 的导入顺序互相纠缠（与协作域同一做法）。

注册方式：``db.init_db`` 会 import 本模块，``SQLModel.metadata.create_all`` 才能看到这些表。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Column, Index, JSON, String, Text
from sqlmodel import Field, SQLModel

from ..models import UTCDateTime, new_id, utcnow


#: 设备域**后来新增的可选列**：SQLite 的 ``create_all`` 只建新表、**不会给已存在的表补列**，
#: 而本地库（``backend/data/coda.db``）含真实数据，禁止删库重建 —— 所以在这里登记一次，
#: 由 ``db.init_db`` 幂等补齐（见 ``db._add_missing_columns``）。
#: 只允许追加「带默认值、旧行可以留空」的列；加新列时必须同时登记在这里。
ADDITIVE_COLUMNS: dict[str, dict[str, str]] = {
    "devices": {
        # 「默认选中」是后加的：老行一律按 0 补上（= 不作默认）。
        "pinned": "BOOLEAN NOT NULL DEFAULT 0",
        # 「发起方持有的令牌」是后加的：老行留空（= 没有令牌，只能校验不能出示）。
        "token_encrypted": "TEXT",
        # 「对端持有的令牌哈希」是后加的（双向配对）：老行留空 = 只接受单方向的执行请求
        # （老配对就是这么工作的，行为不变）。
        "peer_token_hash": "VARCHAR(64)",
    },
}


class Device(SQLModel, table=True):
    """一台执行端。

    两种形态：

    * ``kind="local"`` —— **本机**：平台自己。启动时幂等登记一行（见
      ``devices.service.ensure_local_device``），永远在线，运行行为与升级前完全一致。
    * ``kind="remote"`` —— **远程设备**：另一台跑着 Coda 的机器（Docker / NAS / 服务器）。
      通过配对码登记；本机把对话的每一轮**转发**给它执行，再把事件流转回来。

    ``token_hash`` 是设备令牌的 sha256（明文只在配对响应里出现一次，与 PAT 同一口径）。
    本机设备没有令牌 —— 它不需要被别的机器调用。
    """

    __tablename__ = "devices"
    __table_args__ = (
        # 设备列表按归属 + 状态排（界面按这个顺序显示）。
        Index("ix_devices_owner_status", "owner_id", "status"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    #: 归属：设备是用户资产（与网关 / 智能体同一口径）。本机设备归平台，记空。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    name: str = Field(default="", sa_column=Column(String(120), nullable=False))
    #: 操作系统标识：``windows`` / ``macos`` / ``linux`` / ``unknown``（只展示，不参与逻辑）。
    platform: str = Field(default="unknown", sa_column=Column(String(32), nullable=False))
    #: ``local``（本机）/ ``remote``（远程）。
    kind: str = Field(default="remote", sa_column=Column(String(16), nullable=False))
    #: 远程设备的地址（``http://host:port`` 或 ``https://…``）；本机设备为空。
    endpoint: str | None = Field(default=None, sa_column=Column(String(300)))
    #: 设备令牌的 sha256（唯一索引）：执行方用它校验来客，发起方用它反查。
    token_hash: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: **我出示给对端**的设备令牌（**加密**落库）：转发每一轮都要出示它。
    #: 双向配对时执行方那一侧也有这一列（它要凭来客自签的那枚反向连回去）。
    token_encrypted: str | None = Field(default=None, sa_column=Column(Text))
    #: **入站**令牌哈希：双向配对时对端出示它向我发起执行。
    #: 只在「双向配对」建立的行上有值；老行为空 = 只接受单方向的执行请求
    #: （老配对就是这么工作的，行为不变）。设备表很小（每台机器个位数行），
    #: 不建索引 —— 老库补列也补不出索引，两边保持一致。
    peer_token_hash: str | None = Field(default=None, sa_column=Column(String(64)))
    #: 设备自报的能力（心跳带来）：``{"kernels": ["claude-code"], "shell": true, …}``。
    #: 「自动路由」按它挑设备；界面也拿它提示「这台机器没有某个内核」。
    capabilities: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    #: 设备上的默认工作目录；为空表示由对话自己分配沙箱。
    workspace_dir: str | None = Field(default=None, sa_column=Column(String(500)))
    #: ``online`` / ``offline``。远程设备靠心跳续命，超时由接口读取时重新判定。
    status: str = Field(default="offline", sa_column=Column(String(16), nullable=False))
    #: 最近一次心跳时间；超过 ``service.OFFLINE_AFTER`` 就按离线算。
    last_seen_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 「新建对话」默认选中它（方案 07 弹窗里的「记住这台设备」）。
    pinned: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 吊销时间；非空即已吊销（软删除：历史对话仍能显示当时的设备名）。
    revoked_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))


class DevicePairingCode(SQLModel, table=True):
    """一次性配对码。

    主路径：用户在已登录的界面点「配对新设备」→ 生成 6 位码 → 在另一台机器上输入
    地址 + 码 → 换到长效设备令牌。明文码只在生成响应里出现一次，库里只存 sha256。
    """

    __tablename__ = "device_pairing_codes"

    id: str = Field(default_factory=new_id, primary_key=True)
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 配对码的 sha256（唯一索引：同一个码只能用一次）。
    code_hash: str = Field(sa_column=Column(String(64), nullable=False, unique=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    expires_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 用掉的时间；非空即已使用（一次性）。
    used_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))


class DeviceAuditEvent(SQLModel, table=True):
    """设备域的审计流水。

    方案 07 明确要求「转移执行端写审计」：换设备、改绑、吊销、配对都留一条，
    便于事后追「这条对话当时在哪台机器上跑的」。
    """

    __tablename__ = "device_audit_events"
    __table_args__ = (
        # 审计读取按对话 + 时间倒序；按设备也能查（设备页看它自己的历史）。
        Index("ix_device_audit_conv_created", "conversation_id", "created_at"),
        Index("ix_device_audit_device_created", "device_id", "created_at"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 涉及的设备（转移时是新设备；吊销时是被吊销的那台）。
    device_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 涉及的对话；与对话无关的动作（配对 / 吊销）为空。
    conversation_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 动作名：``bind`` / ``transfer`` / ``create`` / ``revoke`` / ``pair`` / ``heartbeat``。
    action: str = Field(sa_column=Column(String(32), nullable=False))
    #: 补充信息（换设备时记下从哪台到哪台）。
    detail: str = Field(default="", sa_column=Column(String(300), nullable=False, default=""))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
