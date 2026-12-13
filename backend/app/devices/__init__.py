"""设备域：一台「执行端」= 一台跑对话的机器。

方案 07「新建会话先选设备」（见 ``demo/device-entry-design``）的落点：
对话与设备**强绑定**，新建对话的第一步就是选执行端，换机器走「转移执行端」并留审计。

分层：这是**叶子层**（与 ``app.egress`` / ``app.credentials`` 同级）——
只依赖 ``app.models`` / ``app.db`` / ``app.security`` / ``app.settings`` 与标准库，
**不 import** ``app.api.*`` / ``app.runtime.*`` / ``app.agents``。
``api`` 层与 ``runtime`` 层都可以依赖它。

模块分工：

* ``tables.py``   —— 三张表（设备 / 配对码 / 审计）与后加列声明；
* ``service.py``  —— 领域逻辑（登记、配对、心跳、审计、自动路由）；
* ``dispatch.py`` —— 转发客户端（把一轮发给远程设备并把事件接回来）。
"""
from __future__ import annotations
