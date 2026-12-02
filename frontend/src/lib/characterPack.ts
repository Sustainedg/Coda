/**
 * 角色高清形象（空会话中央那个「形象」）的取值逻辑。
 *
 * 生图产物按头像包编号落在 `public/characters/<编号>/`，由
 * `scripts/gen_character_assets.py`（单张整理）、`scripts/character_pipeline.py build`
 * （九宫图 + 高清照一起整理）或 `scripts/gen_profession_characters.py`（职业角色批量）
 * 生成，随前端构建一起发布。图片是 1254px 的全身照：
 * `hd.webp` 保留浅灰摄影棚背景，`hd-alpha.webp` 是抠掉背景的透明版 —— 空会话中央
 * 直接摆在页面背景上，用透明版才不会在深色主题里留下一个浅灰方片。
 *
 * 哪些编号有透明版由 `characterPortraits.ts`（生成清单）说了算：九宫格原图与
 * 白底白身角色抠图不可靠，生成脚本会跳过，这里就回退到头像包小图。
 */
import { CHARACTER_PORTRAITS } from './characterPortraits'

const BASE = import.meta.env.VITE_API_BASE ?? ''

/**
 * 角色素材版本：整套形象重新生成时 +1，地址里的查询串跟着变，
 * 浏览器才不会继续拿缓存的旧图（文件名没变，光靠更新文件是刷不掉的）。
 */
const CHARACTER_PACK_REV = '2'

const PORTRAIT_SET = new Set<string>(CHARACTER_PORTRAITS)

/** 这个头像编号有没有可用的角色全身照（没有就走头像包小图兜底）。 */
export function hasCharacterPortrait(preset: string | null | undefined): preset is string {
  return Boolean(preset && PORTRAIT_SET.has(preset))
}

/** 角色全身照（透明版）地址（public 目录，随构建发布，无需鉴权）。 */
export function characterPortraitUrl(preset: string): string {
  return `${BASE}/characters/${preset}/hd-alpha.webp?v=${CHARACTER_PACK_REV}`
}
