/**
 * 空会话中央的形象：选了哪个智能体，就把它的**高清全身照**摆在这里 ——
 * 一眼看清是谁在等你开口；底下踩着光晕，整体轻轻地呼吸浮动，
 * 像站在页面上，而不是一张贴上去的静照。
 *
 * 图片来源优先级：
 * 1. 自定义上传头像（`avatar_file`）—— 用户自己的脸，仍然走 `AgentAvatar`；
 * 2. 角色全身照（`public/characters/<编号>/hd-alpha.webp`）—— 内置头像包对应的
 *    1254px 透明版高清图（原图带浅灰摄影棚背景，透明版专供空会话中央）；
 * 3. 头像包小图 —— 九宫格原图 / 白底白身角色抠图不可靠，或高清图加载失败时兜底。
 *
 * 曾经试过「摆手动画帧」的方案（见 git 历史），但生图模型给不出像素级连续的
 * 帧序列，观感是幻灯片不是动画 —— 相关管线留在 `scripts/gen_mascot_pack.py`，
 * 想再试时有据可依。
 */
import { useEffect, useState } from 'react'
import { characterPortraitUrl, hasCharacterPortrait } from '../lib/characterPack'
import { fallbackAvatarPreset, isAvatarPreset } from '../lib/agentAvatar'
import { AgentAvatar } from './AgentAvatar'

export function MascotStage({
  avatar,
  avatarPreset,
  avatarFile,
  agentId,
  agentName,
}: {
  /** 智能体的老 emoji 字段（已下线，仅作兜底挑头像包的种子，见 AgentAvatar） */
  avatar?: string | null
  /** 智能体的内置头像包编号（透明背景版，随前端发布） */
  avatarPreset?: string | null
  /** 智能体的自定义头像文件名 */
  avatarFile?: string | null
  /** 智能体 id：取自定义头像图要用 */
  agentId?: string | null
  /** 智能体名字：悬浮提示 */
  agentName?: string | null
}) {
  // 与 AgentAvatar 同一套「显式头像包 > 按 id 稳定兜底」的取图规则，保证中央形象和
  // 气泡头像永远是同一个人。
  const preset = isAvatarPreset(avatarPreset) ? avatarPreset : fallbackAvatarPreset(agentId ?? avatar)
  const hasCustom = Boolean(agentId && avatarFile)
  /** 高清全身照加载失败（素材缺失 / 网络问题）：回退到头像包小图，不留裂图。 */
  const [portraitFailed, setPortraitFailed] = useState(false)
  useEffect(() => setPortraitFailed(false), [preset])
  const showPortrait = !hasCustom && !portraitFailed && hasCharacterPortrait(preset)

  return (
    <div className="mascot-stage" role="img" aria-label={`与「${agentName ?? '智能体'}」的对话已就绪`}>
      {/* 大头像：呼吸浮动 + 轻微摇摆由 CSS 动画负责（mascot-stage 那套）。 */}
      <span className="mascot-avatar">
        {showPortrait ? (
          <img
            className="mascot-character"
            src={characterPortraitUrl(preset)}
            alt=""
            title={agentName ?? undefined}
            onError={() => setPortraitFailed(true)}
          />
        ) : (
          <AgentAvatar
            avatar={avatar}
            avatarPreset={avatarPreset}
            avatarFile={avatarFile}
            agentId={agentId}
            title={agentName ?? undefined}
          />
        )}
      </span>
      {/* 脚下的光晕 + 阴影：「站在」页面上的落点感，跟着呼吸同步缩放。 */}
      <span className="mascot-glow" aria-hidden="true" />
      <span className="mascot-shadow" aria-hidden="true" />
    </div>
  )
}
