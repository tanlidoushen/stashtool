// ================ TPDB 演员页场景卡（docs/90 §34） ================
// 数据来自演员页「TPDB 场景」页签（`GET /admin/api/stashdb/performer/{id}/tpdb`）：
// 本地 Stash 里那条 theporndb 链接 → TPDB 官方 API 的该演员场景。
//
// 与 StashDB 卡片共用同一套 class（样式在 cards.css，作用域 `.sdb-<root>`），
// 少了指纹/提交数/演员年龄胸型这些 StashDB 独有信息（TPDB 的 API 不提供），
// 多了「TPDB」来源角标与 TPDB 原页按钮。纯函数、零依赖、不碰 DOM。

import { ACTION_ICON, esc, formatDate, formatDuration } from './card.js'

// TPDB 的演员对象没有可靠的性别字段（每秒几千条也只零星带 gender），
// 所以头像统一用中性紫渐变，不按性别分色，也不画 ♀/♂。
const PERF_AVATAR_BG = 'linear-gradient(135deg, #9c27b0 0%, #673ab7 100%)'

function actionLink(href, glyph, title, extraClass = '') {
	if (!href) return ''
	const attrs = href.startsWith('#')
		? `href="${esc(href)}"`
		: `href="${esc(href)}" target="_blank" rel="noopener noreferrer"`
	return `<a class="sdb-act${extraClass ? ` ${extraClass}` : ''}" ${attrs} title="${esc(title)}" aria-label="${esc(title)}">${glyph}</a>`
}

/** 磁力搜索关键词 = 标题；全局搜索 = 站点(去空格) + 女演员名（与 card.js 同口径） */
function buildKeywords(scene) {
	const title = String(scene.title || '')
	const femaleNames = (scene.performers || [])
		.filter((item) => item && (item.gender === 'FEMALE' || item.gender === 'TRANSGENDER_FEMALE'))
		.map((item) => item.name)
		.filter(Boolean)
	const site = scene.site && scene.site.name ? String(scene.site.name).replace(/\s+/g, '') : ''
	return { magnet: title, global: [site, ...femaleNames].filter(Boolean).join(' ') }
}

/** PornoLab 弹窗的匹配元数据（与 card.js 的 buildMatchScene 同形状：标题/片商/日期/女演员/番号） */
function matchScene(scene) {
	if (!scene) return null
	const performers = (scene.performers || [])
		.filter((item) => item && (item.gender === 'FEMALE' || item.gender === 'TRANSGENDER_FEMALE'))
		.map((item) => item.name)
		.filter(Boolean)
	return {
		title: String(scene.title || '').trim(),
		studio: scene.site && scene.site.name ? String(scene.site.name) : '',
		date: String(scene.date || '').slice(0, 10),
		performers,
		code: '',
	}
}

/**
 * PornoLab 原生搜索按钮（docs/93）：`data-sdb-pl` 上的点击由 App.vue 挂的 PornolabSearch
 * 在 document 上统一接管；带 `data-sdb-scene` 时走「片商 + 标题」窄查询 + 打分排序。
 */
function pornolabButton(keyword, scene) {
	if (!keyword && !(scene && scene.title)) return ''
	const label = (scene && scene.title) || keyword
	const attrs = ['type="button"', 'class="sdb-act"', `data-sdb-pl="${esc(label)}"`]
	if (scene && scene.title) attrs.push(`data-sdb-scene="${esc(JSON.stringify(scene))}"`)
	attrs.push(`title="${esc(`PornoLab 搜索: ${label}`)}"`, 'aria-label="PornoLab 搜索"')
	return `<button ${attrs.join(' ')}>${ACTION_ICON.magnet}</button>`
}

function renderPerformers(scene) {
	const list = (scene.performers || []).filter((item) => item && item.name)
	if (!list.length) return ''
	const items = list.map((performer) => {
		const name = String(performer.name)
		const href = String(performer.url || '')
		const initial = name.charAt(0).toUpperCase() || '?'
		const attrs = href
			? `href="${esc(href)}" target="_blank" rel="noopener noreferrer"`
			: ''
		return `<a class="sdb-perf" ${attrs} title="${esc(`${name}（在 TPDB 打开）`)}">
                        <span class="sdb-perf-avatar" style="background:${PERF_AVATAR_BG}">
                            <span class="fallback">${esc(initial)}</span>
                        </span>
                        <span class="sdb-perf-name">${esc(name)}</span>
                    </a>`
	}).join('')
	return `<div class="sdb-card-perfs">${items}</div>`
}

/**
 * TPDB 的图都走服务端代取（`GET {base}/tpdb-img?url=`）：图床在浏览器侧可能取不到，
 * 而且 `<img>` 带不了 `X-Admin-Token`，token 只能挂 `api_key` 查询串。
 */
function imageSrc(ctx, url) {
	if (!url) return ''
	const base = String((ctx && ctx.base) || '/admin/api/stashdb').replace(/\/+$/, '')
	const key = ctx && ctx.apiKey ? `&api_key=${encodeURIComponent(ctx.apiKey)}` : ''
	return `${base}/tpdb-img?url=${encodeURIComponent(String(url))}${key}`
}

/**
 * 渲染一张 TPDB 场景卡。返回 `<div class="col-3" data-tpdb-scene-id=…>` 的 HTML 字符串。
 * @param {object} scene 后端 `scenes[]` 的一项
 * @param {object} [ctx] `{ base, apiKey }`：base 是后端前缀（图片代取走它）
 */
export function renderTpdbCardHTML(scene, ctx = {}) {
	if (!scene) return ''
	const url = String(scene.url || '')
	const linkAttrs = url ? `href="${esc(url)}" target="_blank" rel="noopener noreferrer"` : ''
	const thumb = imageSrc(ctx, scene.thumbnail || scene.poster || '')
	const title = String(scene.title || '').trim() || '无标题'
	const local = scene.local || null
	const localHref = local ? String(local.url || '') : ''
	const site = scene.site || {}
	const siteHref = String(site.tpdbUrl || site.url || '')
	const siteAttrs = siteHref ? `href="${esc(siteHref)}" target="_blank" rel="noopener noreferrer"` : ''
	const dateStr = formatDate(scene.date)
	const durationStr = formatDuration(scene.duration)

	const badges = [
		local
			? `<a class="sdb-badge sdb-local-badge" href="${esc(localHref)}" target="_blank" rel="noopener noreferrer" title="已在本地库中，点击播放">在库</a>`
			: '',
		'<span class="sdb-badge spacer" title="数据来源：ThePornDB 演员详情页">TPDB</span>',
	].filter(Boolean).join('')

	const metaParts = [
		site.name ? `<a ${siteAttrs} title="${esc(`工作室：${site.name}`)}">${esc(site.name)}</a>` : '',
		dateStr ? `<span class="num">${esc(dateStr)}</span>` : '',
		durationStr ? `<span class="num sdb-card-meta-extra">${esc(durationStr)}</span>` : '',
	].filter(Boolean).join('')

	const mediaInner = thumb
		? `<img class="sdb-card-img" alt="${esc(title)}" src="${esc(thumb)}" loading="lazy">`
		: '<span class="sdb-card-ph">🎬</span>'

	const keywords = buildKeywords(scene)
	const magnetHref = ctx.searchLinks && ctx.searchLinks.magnetUrl && keywords.magnet
		? `${ctx.searchLinks.magnetUrl}${encodeURIComponent(keywords.magnet)}` : ''
	const globalHref = ctx.searchLinks && ctx.searchLinks.globalSearchUrl && keywords.global
		? `${ctx.searchLinks.globalSearchUrl}${encodeURIComponent(keywords.global)}` : ''

	// 与 StashDB 卡片同一套操作行：播放 / 磁力（优先 PornoLab 弹窗）/ 全局搜索 / TPDB 原页
	const actions = [
		local ? actionLink(localHref, ACTION_ICON.play, '本地已有，点击播放', ' local') : '',
		ctx.pornolab
			? pornolabButton(keywords.magnet, matchScene(scene))
			: actionLink(magnetHref, ACTION_ICON.magnet, '磁力搜索'),
		actionLink(globalHref, ACTION_ICON.globe, '全局搜索'),
		actionLink(url, ACTION_ICON.external, '在 TPDB 打开'),
	].filter(Boolean).join('')

	return `<div class="col-3" data-tpdb-scene-id="${esc(scene.id || '')}">
            <article class="sdb-card">
                <div class="sdb-card-media">
                    <a class="sdb-card-media-link" ${linkAttrs} tabindex="-1" aria-hidden="true">${mediaInner}</a>
                    <span class="sdb-card-scrim" aria-hidden="true"></span>
                    <div class="sdb-card-badges">${badges}</div>
                    <div class="sdb-card-bottom">
                        <a class="sdb-card-title" ${linkAttrs} title="${esc(title)}">${esc(title)}</a>
                        <div class="sdb-card-meta">${metaParts}</div>
                    </div>
                </div>
                ${renderPerformers(scene)}
                <div class="sdb-card-actions">${actions}</div>
            </article>
        </div>`
}
