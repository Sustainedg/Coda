"""桌面端设置页的信息架构守卫。

设置按**类型**分标签页：一页只放一类设置，只读信息（版本记录）收进「关于」。
分页只是分组 —— 各项设置的组件与文档语义都没变，这条守卫防的是后续改动
把分页拆掉、或又把只读信息摊回每个标签页里。

**移动端设置页不跟这套**（它刻意只留「现在要动的开关」，见 AGENTS.md），因此这里只读桌面端那一份。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
FRONTEND = REPO / "frontend"

needs_frontend = pytest.mark.skipif(not FRONTEND.is_dir(), reason="未检出前端源码目录")

#: 桌面端设置页：标签分组的信息架构就在这一个文件里。
SETTINGS = FRONTEND / "src" / "pages" / "SettingsPage.tsx"


@needs_frontend
def test_desktop_settings_is_grouped_into_tabs_by_type():
    """设置页把每一类设置放进自己的标签页（标签栏复用全站的 `.tabs` / `.tab`）。

    IM 不在设置页里：它是按智能体绑定的通道，收在每个智能体设定页的「IM」标签
    （见 `test_im_lives_in_the_agent_settings_page`）。
    """
    page = SETTINGS.read_text(encoding="utf-8")
    assert "const TABS" in page, "设置页缺少标签页定义"
    assert "className={`tab" in page, "标签栏应当复用全站的 `.tab` 样式"

    for key, label, component in (
        ("system", "系统", "THEME_OPTIONS"),
        ("chat", "对话", "<TitleSettingsSection />"),
        ("gateways", "网关", "<GatewayManager />"),
        ("credentials", "凭据", "<CredentialVault />"),
        ("backup", "备份", "<BackupPanel />"),
        ("kernels", "内核管理", "<KernelManager />"),
        ("about", "关于", "版本记录"),
    ):
        assert f"id: '{key}', label: '{label}'" in page, f"设置页少了「{label}」这个标签"
        assert f"tab === '{key}'" in page, f"少了「{label}」标签页的分支"
        assert component in page, f"「{label}」标签页里没有对应的内容（{component}）"

    # 「系统」标签收外观主题与网络代理（原「外观」「网络」两个标签已并入）。
    assert "id: 'appearance'" not in page, "「外观」标签已并入「系统」，设置页不该再有"
    assert "id: 'network'" not in page, "「网络」标签已并入「系统」，设置页不该再有"
    system_block = page.split("tab === 'system'", 1)[1].split("tab === '", 1)[0]
    assert "THEME_OPTIONS" in system_block, "「系统」标签页里要有外观主题"
    assert "<ProxySettings />" in system_block, "「系统」标签页里要有网络代理"

    # 备份是平台级运维动作（后端 /api/backup/* 限管理员）：标签与面板都要存在，
    # 且渲染分支必须带管理员条件，不能对普通成员显示（否则只会拿到 403）。
    assert "item.id === 'backup'" in page, "「备份」标签要按管理员过滤（item.id === 'backup'）"
    backup_block = page.split("tab === 'backup'", 1)[1].split("tab === '", 1)[0]
    assert "isAdmin && <BackupPanel />" in backup_block, "「备份」标签页内容必须限管理员"

    # IM 标签已经移进智能体设定页，设置页不得再出现。
    assert "id: 'im'" not in page, "IM 已移到智能体设定页，设置页不该再有「IM」标签"
    assert "ImSettings" not in page, "设置页不该再引用 ImSettings（已并入 AgentImSettings）"


@needs_frontend
def test_im_lives_in_the_agent_settings_page():
    """IM 绑定收在每个智能体设定页的「IM」标签里（不再挂在平台设置页）。"""
    edit = FRONTEND / "src" / "pages" / "AgentEditPage.tsx"
    assert edit.is_file(), "缺少智能体设定页 AgentEditPage.tsx"
    page = edit.read_text(encoding="utf-8")
    for marker in ("id: 'im', label: 'IM'", "AgentImSettings", "AgentUsagePanel"):
        assert marker in page, f"智能体设定页少了 {marker}"
    # 关键标签齐全（其中 IM 与统计只属于单个智能体，所以入口在这页）。
    for tab_id, label in (
        ("basic", "基础信息"),
        ("skills", "技能"),
        ("mcp", "MCP"),
        ("im", "IM"),
        ("usage", "统计"),
    ):
        assert f"id: '{tab_id}', label: '{label}'" in page, f"智能体设定页少了「{label}」标签"

    app = (FRONTEND / "src" / "App.tsx").read_text(encoding="utf-8")
    assert 'path="/agents/:agentId"' in app, "桌面端要挂上智能体设定页路由"

    # 编辑入口是跳转路由，不再有编辑弹窗。
    agents = (FRONTEND / "src" / "pages" / "AgentsPage.tsx").read_text(encoding="utf-8")
    assert "AgentModal" not in agents, "编辑弹窗 AgentModal 应已删除（改为整页路由）"
    assert "/agents/${agent.id}" in agents, "智能体卡片的「设定」要跳转整页"
    # 「新建」是弹窗（见 test_new_agent_is_created_from_a_dialog），不再跳独立页面。
    assert "AgentCreateDialog" in agents, "桌面端「新建智能体」要用弹窗"
    assert "navigate('/agents/new')" not in agents, "「新建智能体」不该再跳 /agents/new"


@needs_frontend
def test_agent_settings_splits_memory_and_env_into_their_own_tabs():
    """设定页按「一块信息一个标签」分组：记忆 / 环境变量各有自己的标签与保存按钮。

    这条守卫钉住的是**信息架构**（不是样式）：
    - 「记忆」标签里只有「核心记忆 + 用户偏好」两个输入框与保存按钮（不再有知识库区块），
      **不含**身份介绍（系统提示词）—— 身份介绍归「基础信息」；
    - 「环境变量」标签里是凭据（凭据即运行时注入的环境变量）；
    - 两端（桌面 / 移动）的标签清单必须一致：移动端不是桌面端的窄屏版，
      设定页的分组也要对齐。
    """
    desktop = (FRONTEND / "src" / "pages" / "AgentEditPage.tsx").read_text(encoding="utf-8")
    mobile = (FRONTEND / "src" / "mobile" / "pages" / "MobileAgentEditPage.tsx").read_text(
        encoding="utf-8"
    )

    # 两端的标签 id 清单一致（顺序也一致：标签栏是同一件事的两个实现）。
    def tab_ids(source: str) -> list[str]:
        block = source.split("const EDIT_TABS = [", 1)[1].split("] as const", 1)[0]
        return re.findall(r"id: '([a-z]+)'", block)

    expected = ["basic", "model", "memory", "env", "skills", "mcp", "im", "usage"]
    assert tab_ids(desktop) == expected, f"桌面端标签清单应为 {expected}"
    assert tab_ids(mobile) == expected, f"移动端标签清单应与桌面端一致：{expected}"

    # 记忆标签：只有核心记忆 + 用户偏好两个输入框，**不含**知识库区块与身份介绍。
    memory_block = desktop.split("function AgentMemoryPanel", 1)[1].split("\nfunction ", 1)[0]
    assert "MemoryField" in memory_block, "记忆标签要渲染记忆字段"
    assert memory_block.count("<MemoryField") == 2, "记忆标签只保留核心记忆 + 用户偏好两个输入框"
    assert "KnowledgeBaseFields" not in memory_block, "记忆标签不再有知识库区块"
    assert "reloadMemory" not in memory_block and "stale.memory" not in memory_block
    assert "systemPrompt" not in memory_block, "记忆标签不该放身份介绍（系统提示词归基础信息标签）"

    # 移动端「记忆」标签同样只有两个输入框与保存按钮。
    mobile_memory = mobile.split("function AgentMemoryPanel", 1)[1].split("\nfunction ", 1)[0]
    assert mobile_memory.count("<MemoryField") == 2
    assert "KnowledgeBaseFields" not in mobile_memory
    assert "reloadMemory" not in mobile_memory and "stale.memory" not in mobile_memory

    # 环境变量标签：凭据编辑器。
    env_block = desktop.split("function AgentEnvPanel", 1)[1].split("\nfunction ", 1)[0]
    assert "CredentialEditor" in env_block, "环境变量标签要渲染凭据编辑器"

    # 每个分区自己保存：草稿 hook 只在页面里调一次，各标签页拿到同一份。
    assert desktop.count("useAgentDraft(") == 1, "草稿 hook 只能在页面里调一次（否则各标签页各存一份 options）"
    assert mobile.count("useAgentDraft(") == 1, "草稿 hook 只能在移动端页面里调一次"


@needs_frontend
def test_agent_settings_nav_sits_in_a_left_rail():
    """桌面端设定页：标签竖排在左，页头不放简介，顶部腾出来列「事实」。

    页头原来有一行「一句话简介」+ 一条横向标签栏；简介改成只在「基础信息」里
    编辑（`tagline` 字段还在，只是不再占页头），标签栏移到左侧竖排，页头这一行
    就能把分组 / 内核 / 网关 / 模型 / 记忆 / 技能 / MCP / 凭据一起列出来。
    移动端不跟这套（窄屏放不下左栏），仍用可横滑的标签条。
    """
    page = (FRONTEND / "src" / "pages" / "AgentEditPage.tsx").read_text(encoding="utf-8")
    assert "agent-setup-layout" in page, "桌面端设定页应是「左栏标签 + 右栏内容」两列布局"
    assert "agent-setup-nav" in page, "桌面端设定页缺少左侧竖排标签栏"
    assert 'className="settings-tabbar"' not in page, "标签栏不该再横在页头下面"

    # 页头（.agent-setup-head 那一块）里不再渲染简介。
    head = page.split('"page-header settings-head agent-setup-head"', 1)[1].split("</header>", 1)[0]
    assert "page-desc" not in head, "页头不该再有简介行（简介归「基础信息」标签）"
    assert "tagline" not in head, "页头不该再读 tagline"

    css = (FRONTEND / "src" / "index.css").read_text(encoding="utf-8")
    layout = css.split(".agent-setup-layout {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns" in layout, "左侧标签栏要用栅格占一列（不能和内容叠在一起）"
    assert ".agent-nav-item.active" in css, "竖排标签要有选中态样式"


@needs_frontend
def test_new_agent_is_created_from_a_dialog():
    """新建智能体是列表页的弹窗：只收起手信息，建完进设定页继续完善。

    这里钉的是**信息架构**（不是样式）：
    - 弹窗问 头像 / 名称 / 分组 / 内核 / 网关 / 模型 / 身份介绍（系统提示词）——
      分组与网关要一起问，否则「自建内核自带网关」这类设定建完容易被漏掉；
    - 凭据、技能、MCP、知识库、适配器参数这些「进去了再配」的东西不许进弹窗；
    - 桌面端与移动端复用同一个 `AgentCreateDialog`（移动端由 `Modal` 呈现为底部弹层）；
    - `/agents/new` 不再是新建页，只是老书签的重定向。
    """
    dialog = (FRONTEND / "src" / "components" / "AgentCreateDialog.tsx").read_text(encoding="utf-8")
    for marker in (
        "AgentAvatarPicker",
        "ModelPicker",
        "系统提示词",
        "分组",
        "网关",
        "group_name",
        "gateway_id",
        "api.createAgent",
    ):
        assert marker in dialog, f"新建弹窗少了 {marker}"
    for absent in ("CredentialEditor", "SkillPicker", "McpPicker", "KnowledgeBaseFields", "DynamicForm"):
        assert absent not in dialog, f"新建弹窗不该出现 {absent}（那是设定页的事）"

    # 两端的列表页都用这个弹窗，不再跳新建页。
    for page in ("src/pages/AgentsPage.tsx", "src/mobile/pages/MobileAgentsPage.tsx"):
        source = (FRONTEND / page).read_text(encoding="utf-8")
        assert "AgentCreateDialog" in source, f"{page} 要用新建弹窗"
        assert "/agents/new" not in source, f"{page} 不该再跳 /agents/new"

    # 设定页不再有「新建」分支（新建不再是这一页的职责）。
    for page in ("src/pages/AgentEditPage.tsx", "src/mobile/pages/MobileAgentEditPage.tsx"):
        source = (FRONTEND / page).read_text(encoding="utf-8")
        assert "creating = false" not in source, f"{page} 不该再接收 creating"
        assert "AgentCreatePanel" not in source, f"{page} 不该再内嵌新建表单"

    # 老路由保留成重定向：书签与旧链接不会 404。
    for app_name in ("src/App.tsx", "src/mobile/MobileApp.tsx"):
        app = (FRONTEND / app_name).read_text(encoding="utf-8")
        assert "<AgentEditPage creating" not in app and "<MobileAgentEditPage creating" not in app
        route = app.split('path="/agents/new"', 1)[1].split("/>", 1)[0]
        assert 'to="/agents"' in route and "replace" in route, f"{app_name} 的 /agents/new 应当是重定向"


@needs_frontend
def test_kernel_management_is_not_nested_behind_another_entry():
    """内核管理只有一份，别再嵌套一个「运行时」入口 + 适配器清单。

    这里同时钉住两件事：设置页里不再有指向 `/runtimes` 的入口 / 已注册的适配器清单，
    而老地址 `/runtimes` 仍能落到「设置 → 内核管理」（书签不失效）。
    """
    page = SETTINGS.read_text(encoding="utf-8")
    assert "navigate('/runtimes')" not in page, "设置页不该再嵌一个「运行时」入口（会与内核管理页重复）"
    assert "settings-entries" not in page, "「配置入口」那一排按钮已不再需要"
    assert "已注册的适配器" not in page, "适配器清单已删（内核卡片就在内核管理页里）"
    assert "如何接入一个新的智能体" not in page, "接入说明随适配器清单一并移出设置页"

    app = (FRONTEND / "src" / "App.tsx").read_text(encoding="utf-8")
    assert 'path="/runtimes"' in app, "老地址 /runtimes 要保留重定向"
    assert "/settings?tab=kernels" in app, "/runtimes 应当重定向到「设置 → 内核管理」"
    assert "RuntimesPage" not in app, "桌面端不再有独立的运行时页面"


@needs_frontend
def test_kernel_card_opens_a_dedicated_detail_page():
    """内核卡片点进独立详情页（不是弹层）：信息 / 账号 / 维护都放在页面里。

    账号池与多账号轮询会继续长在这一页，所以地址必须可深链、刷新可恢复。
    """
    app = (FRONTEND / "src" / "App.tsx").read_text(encoding="utf-8")
    assert 'path="/settings/kernels/:runtimeId"' in app, "内核详情要有可深链的独立路由"
    assert "<KernelDetailPage />" in app, "路由要渲染 KernelDetailPage"

    manager = (FRONTEND / "src" / "components" / "KernelManager.tsx").read_text(encoding="utf-8")
    assert "/settings/kernels/${encodeURIComponent(runtime.id)}" in manager, "点卡片应跳到该内核的详情页"
    assert "openId" not in manager, "详情不再是弹层，列表组件不该再维护 openId"
    # 「添加内核」仍用弹层（局部表单），但**内核详情**不能再有弹层：详情已经独立成页。
    for marker in ("<KernelDetail", "function KernelDetail("):
        assert marker not in manager, "内核详情已改为独立页面，列表不该再渲染详情弹层"

    page = FRONTEND / "src" / "pages" / "KernelDetailPage.tsx"
    assert page.is_file(), "缺少内核详情页 KernelDetailPage.tsx"
    source = page.read_text(encoding="utf-8")
    for marker in ("账号", "维护", "任务日志", "onSwitchAccount"):
        assert marker in source, f"内核详情页少了「{marker}」相关内容"


@needs_frontend
def test_version_history_lives_in_the_about_tab_without_system_info():
    """版本记录是只读信息，收在「关于」里；系统信息已按需求剔除。"""
    page = SETTINGS.read_text(encoding="utf-8")
    parts = page.split("tab === 'about'", 1)
    assert len(parts) == 2, "设置页里找不到「关于」标签页"
    about = parts[1]
    for marker in ("版本记录", "version-timeline"):
        assert marker in about, f"「关于」标签页里少了{marker}"
    assert "系统信息" not in about, "「关于」标签页不该再展示系统信息"

    # 「正在运行」板块已按需求从「内核管理」页移除（运行状态在对话页与协作页各自可见）。
    kernel = (FRONTEND / "src" / "components" / "KernelManager.tsx").read_text(encoding="utf-8")
    assert "正在运行" not in kernel, "「内核管理」里不该再有「正在运行」板块"
    assert "正在运行" not in about, "「正在运行」不该在「关于」里重复出现"


@needs_frontend
def test_external_mcp_tab_lives_in_settings_and_keeps_existing_tabs():
    """「外部 MCP」是设置页的独立标签；「外部 API」已随外部模型 API 下线移除。"""
    page = SETTINGS.read_text(encoding="utf-8")
    assert "id: 'external-mcp', label: '外部 MCP'" in page
    assert "tab === 'external-mcp' && <ExternalMcpPanel />" in page
    assert "import { ExternalMcpPanel } from '../components/ExternalMcpPanel'" in page
    # 「外部 API」标签与面板已移除（外部模型 API 下线）。
    assert "id: 'external'" not in page
    assert "ExternalApiPanel" not in page
    for key in ("system", "chat", "gateways", "credentials", "backup", "kernels", "about"):
        assert f"id: '{key}'" in page

    panel = (FRONTEND / "src" / "components" / "ExternalMcpPanel.tsx").read_text(
        encoding="utf-8"
    )
    for marker in (
        "listMcpTokens",
        "createMcpToken",
        "updateMcpToken",
        "revokeMcpToken",
        "deleteMcpToken",
        "stdio_proxy",
    ):
        assert marker in panel, f"ExternalMcpPanel 缺少 {marker}"


@needs_frontend
def test_usage_page_hosts_ledger_and_pricing_panels():
    """用量页把「账本明细」与「模型单价」迁入为二级视图（外部 API 面板下线后的承接页）。"""
    page = (FRONTEND / "src" / "pages" / "UsagePage.tsx").read_text(encoding="utf-8")
    assert "UsageLedgerPanel" in page, "用量页应引入账本明细面板"
    assert "UsagePricingPanel" in page, "用量页应引入模型单价面板"
    assert "ledger" in page and "pricing" in page
