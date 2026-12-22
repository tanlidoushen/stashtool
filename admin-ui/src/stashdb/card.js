// ================ StashDB 卡片渲染（移植自 stashdb-proxy/web/card-renderer.js） ================
// 纯函数、零依赖、不碰 DOM、不发请求：只产出 HTML 字符串，交给页面用 v-html 挂上去。
// 与原文件逐函数同构，class / data-* / 内联样式全部保留，保证与旧代理视觉一致。
// 相对原文件只改三处（见 docs/90-StashDB本地化.md §8.3）：
//   1. Config.BASE_URL → ctx.base（默认 /admin/api/stashdb；图片走 /img，国旗走 /flag）；
//   2. 详情链接 → ctx.siteUrl 上的 /scenes|/performers|/studios，一律新窗口打开；
//   3. 新增「在库」角标（ctx.resolveMap 命中才渲染）。
// 样式不在这里注入：由同目录 cards.css 提供（全部作用域在 .sdb-root 下）。

// ---- 常量（原样照抄 config.js）----

// 提交数分级阈值：>50 高 / >20 中 / >5 低 / 其余默认
const SUBMISSION_THRESHOLDS = { LOW: 5, MEDIUM: 20, HIGH: 50 };

// 指纹条底色
const FINGERPRINT_COLORS = {
	LOW: '#4CAF50',
	MEDIUM: '#f093fb',
	HIGH: '#f5576c',
	DEFAULT: '#667eea',
};

// 演员头像渐变（收藏态优先）
const PERFORMER_AVATAR_COLORS = {
	FEMALE: 'linear-gradient(135deg, #f093fb 0%, #f5576c 100%)',
	MALE: 'linear-gradient(135deg, #4facfe 0%, #00f2fe 100%)',
	OTHER: 'linear-gradient(135deg, #9c27b0 0%, #673ab7 100%)',
	FAVORITE_FEMALE: 'linear-gradient(135deg, #FFD700 0%, #FFA500 100%)',
	FAVORITE_MALE: 'linear-gradient(135deg, #FFD700 0%, #FF8C00 100%)',
	FAVORITE_OTHER: 'linear-gradient(135deg, #FFD700 0%, #DAA520 100%)',
};

// 胸型图标：天然 🍈 / 增强(假体) 💉 / 未知 ❔
const BREAST_MARKS = { NATURAL: '🍈', FAKE: '💉', UNKNOWN: '❔' };
const BREAST_LABELS = { NATURAL: '天然', FAKE: '增强(假体)', UNKNOWN: '未知' };

// 默认站点（发布版只出现公开地址）
const DEFAULT_SITE_URL = 'https://stashdb.org';
const DEFAULT_BASE = '/admin/api/stashdb';

// ---- 基础工具 ----

/**
 * HTML 转义（替代原文件里 document.createElement('span') + textContent 的写法）。
 * 所有拼进 markup 的文本/属性值都必须过这里。
 */
export function esc(value) {
	if (value === null || value === undefined) return '';
	return String(value).replace(/[&<>"']/g, (ch) => {
		switch (ch) {
			case '&': return '&amp;';
			case '<': return '&lt;';
			case '>': return '&gt;';
			case '"': return '&quot;';
			default: return '&#39;';
		}
	});
}

/** 时长：秒 → m:ss / h:mm:ss */
export function formatDuration(seconds) {
	if (!seconds) return '';
	const h = Math.floor(seconds / 3600);
	const m = Math.floor((seconds % 3600) / 60);
	const s = seconds % 60;
	if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
	return `${m}:${String(s).padStart(2, '0')}`;
}

/** 发行日期：只留 YYYY-MM-DD */
export function formatDate(dateStr) {
	if (!dateStr) return '';
	return String(dateStr).slice(0, 10);
}

/** 提交数合计 */
export function getTotalSubmissions(fingerprints) {
	if (!fingerprints || !fingerprints.length) return 0;
	return fingerprints.reduce((sum, fp) => sum + (fp.submissions || 0), 0);
}

/** 提交数 → 指纹条颜色 */
export function getFingerprintColor(totalSubmissions) {
	if (totalSubmissions > SUBMISSION_THRESHOLDS.HIGH) return FINGERPRINT_COLORS.HIGH;
	if (totalSubmissions > SUBMISSION_THRESHOLDS.MEDIUM) return FINGERPRINT_COLORS.MEDIUM;
	if (totalSubmissions > SUBMISSION_THRESHOLDS.LOW) return FINGERPRINT_COLORS.LOW;
	return FINGERPRINT_COLORS.DEFAULT;
}

/** 从外链取主机名（取不到给「链接」，与 Utils.getDomainFromUrl 同口径） */
function getDomainFromUrl(url) {
	try {
		return new URL(url).hostname.replace('www.', '');
	} catch {
		return '链接';
	}
}

// ---- 渲染上下文 ----

/**
 * 建渲染上下文。页面（useStashdbView / StashDB.vue）负责提供这些值：
 * @param {object} opts
 * @param {string} [opts.base]        后端前缀，默认 /admin/api/stashdb（图片/国旗/图标都走它）
 * @param {string} [opts.apiKey]      stashdb API key；图片请求带不了 header，非空时拼 &api_key=
 * @param {string} [opts.siteUrl]     站点根地址，拼详情链接（默认 https://stashdb.org）
 * @param {string} [opts.localUrl]    本地库地址兜底（resolveMap 条目没给 url 时用）
 * @param {object} [opts.resolveMap]  { [sceneId]: { url?, localId? } } 在库命中表
 * @param {object} [opts.searchLinks] { magnetUrl, globalSearchUrl } 指纹条 🔍/🌐 前缀
 */
export function createCardContext(opts = {}) {
	const base = String(opts.base || DEFAULT_BASE).replace(/\/+$/, '');
	const siteUrl = String(opts.siteUrl || DEFAULT_SITE_URL).replace(/\/+$/, '');
	return {
		base,
		apiKey: opts.apiKey ? String(opts.apiKey) : '',
		siteUrl,
		// 演员详情页：非空时卡片里的演员头像/名字链到本地页面（docs/90 §13.4），
		// 空串 = 老行为（跳外站新窗口）。值形如 '/stashdb/performer/'。
		performerPath: opts.performerPath ? String(opts.performerPath) : '',
		// 工作室详情页（docs/90 §14）：同上，值形如 '/stashdb/studio/'。
		studioPath: opts.studioPath ? String(opts.studioPath) : '',
		// 场景详情页（docs/90 §19.3）：值形如 '/stashdb/scene/'，空串 = 跳外站。
		scenePath: opts.scenePath ? String(opts.scenePath) : '',
		localUrl: opts.localUrl ? String(opts.localUrl) : '',
		resolveMap: opts.resolveMap || {},
		searchLinks: {
			magnetUrl: (opts.searchLinks && opts.searchLinks.magnetUrl) || '',
			globalSearchUrl: (opts.searchLinks && opts.searchLinks.globalSearchUrl) || '',
		},
	};
}

/** 图片地址；apiKey 非空时追加 &api_key=（图片请求带不了 header） */
function imageUrl(ctx, imageId, maxheight) {
	if (!imageId) return '';
	const key = ctx.apiKey ? `&api_key=${encodeURIComponent(ctx.apiKey)}` : '';
	return `${ctx.base}/img/${encodeURIComponent(imageId)}?maxheight=${maxheight}${key}`;
}

/** 国旗/favicon 也是 `<img>`：同样带不了 header，必须补 api_key（否则开鉴权后 401 显示破图）。 */
function assetUrl(ctx, path) {
	if (!path) return '';
	const key = ctx.apiKey ? `?api_key=${encodeURIComponent(ctx.apiKey)}` : '';
	return `${path}${key}`;
}

function getThumbnailUrl(scene, ctx) {
	if (!scene || !scene.images || !scene.images.length) return '';
	return imageUrl(ctx, scene.images[0].id, 400);
}

function getPerformerAvatarUrl(performer, ctx) {
	if (!performer || !performer.images || !performer.images.length) return '';
	return imageUrl(ctx, performer.images[0].id, 200);
}

function getSceneUrl(scene, ctx) {
	// 本地场景详情页优先（hash 路由同页跳转）；没配 scenePath 时才回外站。
	if (ctx.scenePath) return `#${ctx.scenePath}${encodeURIComponent(scene.id)}`;
	return `${ctx.siteUrl}/scenes/${scene.id}`;
}

function getPerformerUrl(performerId, ctx) {
	// 本地演员详情页优先（router 的 hash 路由，同页跳转）；没配 performerPath 时才回外站。
	if (ctx.performerPath) return `#${ctx.performerPath}${encodeURIComponent(performerId)}`;
	return `${ctx.siteUrl}/performers/${performerId}`;
}

function getStudioUrl(scene, ctx) {
	if (!scene || !scene.studio) return '';
	// 本地工作室详情页优先（同页 hash 跳转）；没配 studioPath 才回外站。
	if (ctx.studioPath) return `#${ctx.studioPath}${encodeURIComponent(scene.studio.id)}`;
	return `${ctx.siteUrl}/studios/${scene.studio.id}`;
}

// ---- 指纹条 ----

/** 磁力搜索关键词 = 标题；全局搜索关键词 = 工作室(去空格) + 女演员名 */
function buildSearchKeywords(scene, femaleNames) {
	const title = (scene && scene.title) || '';
	const studio = scene && scene.studio && scene.studio.name ? String(scene.studio.name).replace(/\s+/g, '') : '';
	const global = [studio, ...(femaleNames || [])].filter(Boolean).join(' ');
	return { magnet: title, global };
}

function renderSearchIcon(type, prefix, keyword) {
	if (!prefix || !keyword) return '';
	const glyph = type === 'magnet' ? '🔍' : '🌐';
	const label = type === 'magnet' ? '磁力搜索' : '全局搜索';
	const href = `${prefix}${encodeURIComponent(keyword)}`;
	return `<a class="sewf-search-icon" data-search-type="${type}" href="${esc(href)}" target="_blank" rel="noopener noreferrer" title="${esc(`${label}: ${keyword}`)}">${glyph}</a>`;
}

// ---- 演员 ----

/** 拍摄日期的周岁；容忍 1996 / 1996-05 这类残缺日期（与 Go parse_date_parts 同口径） */
export function calculateAgeAtScene(birthDate, sceneDate) {
	if (!birthDate || !sceneDate) return null;
	try {
		const birth = new Date(birthDate);
		const scene = new Date(sceneDate);
		if (Number.isNaN(birth.getTime()) || Number.isNaN(scene.getTime())) return null;
		let age = scene.getFullYear() - birth.getFullYear();
		const m = scene.getMonth() - birth.getMonth();
		if (m < 0 || (m === 0 && scene.getDate() < birth.getDate())) age--;
		return age;
	} catch {
		return null;
	}
}

/** 「女演员」= 性别记为女或跨性别女（与后端 window.py 的 FEMALE_GENDERS 同口径） */
export function isFemale(performer) {
	return !!performer && (performer.gender === 'FEMALE' || performer.gender === 'TRANSGENDER_FEMALE');
}

/** 是否含「没有年龄的女演员」：有女演员，但至少一位缺生日/生日或拍摄日期无法解析 */
export function hasUnagedFemale(performers, sceneDate) {
	return (performers || []).some((p) => {
		const perf = p && p.performer;
		return isFemale(perf) && calculateAgeAtScene(perf.birth_date, sceneDate) === null;
	});
}

/** 女演员数量 */
export function countFemalePerformers(performers) {
	return (performers || []).filter((p) => p && isFemale(p.performer)).length;
}

// ---- 胸型（天然 / 增强(假体) / 未知）----

/** 胸型图标只给非男演员显示（女 + 跨性别/间性/非二元），与后端标记口径一致 */
export function showsBreast(performer) {
	return !!performer && performer.gender !== 'MALE';
}

/** stashdb 的 breast_type：NATURAL | FAKE | NA（可空）→ natural | fake | unknown */
export function breastKind(performer) {
	const t = performer && performer.breast_type;
	if (t === 'NATURAL') return 'natural';
	if (t === 'FAKE') return 'fake';
	return 'unknown';
}

export function breastMark(performer) {
	return BREAST_MARKS[breastKind(performer).toUpperCase()];
}

export function breastLabel(performer) {
	return BREAST_LABELS[breastKind(performer).toUpperCase()];
}

/** 场景级标记（与后端 winEntry 的 hasNatural/hasFake/hasMale 口径一致） */
export function hasNaturalBreast(performers) {
	return (performers || []).some((p) => showsBreast(p && p.performer) && breastKind(p.performer) === 'natural');
}

export function hasFakeBreast(performers) {
	return (performers || []).some((p) => showsBreast(p && p.performer) && breastKind(p.performer) === 'fake');
}

export function hasMalePerformer(performers) {
	return (performers || []).some((p) => !!(p && p.performer && p.performer.gender === 'MALE'));
}

/** 「其他性别」演员（卡片小字上显示 ⚧ 的那一组：非 FEMALE 也非 MALE）
 *  —— TRANSGENDER_* / NON_BINARY / INTERSEX / UNKNOWN 全算，角标 ⚧N 用 */
export function otherGenderPerformers(performers) {
	return (performers || [])
		.map((p) => p && p.performer)
		.filter((perf) => !!perf && perf.gender !== 'FEMALE' && perf.gender !== 'MALE');
}

// 组内比较：年龄小的在前（无生日信息者排末尾，同岁按名字保证稳定）
function comparePerformersByAge(pa, pb, sceneDate) {
	const aa = calculateAgeAtScene(pa.birth_date, sceneDate);
	const ab = calculateAgeAtScene(pb.birth_date, sceneDate);
	if (aa === null && ab === null) return String(pa.name || '').localeCompare(String(pb.name || ''));
	if (aa === null) return 1;
	if (ab === null) return -1;
	if (aa !== ab) return aa - ab;
	return String(pa.name || '').localeCompare(String(pb.name || ''));
}

/** 排序：女演员在前 → 男演员在后 → 其它居中；同性内收藏优先、再按年龄升序 */
export function sortPerformers(performers, sceneDate) {
	return [...(performers || [])].sort((a, b) => {
		const pa = a.performer;
		const pb = b.performer;
		if (isFemale(pa) && !isFemale(pb)) return -1;
		if (!isFemale(pa) && isFemale(pb)) return 1;
		if (pa.gender === pb.gender) {
			if (pa.is_favorite && !pb.is_favorite) return -1;
			if (!pa.is_favorite && pb.is_favorite) return 1;
			return comparePerformersByAge(pa, pb, sceneDate);
		}
		if (pa.gender === 'MALE' && pb.gender !== 'MALE') return 1;
		if (pa.gender !== 'MALE' && pb.gender === 'MALE') return -1;
		return comparePerformersByAge(pa, pb, sceneDate);
	});
}

/** 头像底色渐变（收藏 / 性别的六档） */
export function getPerformerAvatarBg(performer) {
	const C = PERFORMER_AVATAR_COLORS;
	if (performer.is_favorite) {
		if (performer.gender === 'FEMALE') return C.FAVORITE_FEMALE;
		if (performer.gender === 'MALE') return C.FAVORITE_MALE;
		return C.FAVORITE_OTHER;
	}
	if (performer.gender === 'FEMALE') return C.FEMALE;
	if (performer.gender === 'MALE') return C.MALE;
	return C.OTHER;
}

/** 演员行：头像 + 名字 + 性别/年龄/胸型（docs/90 §15，MP 媒体卡的信息条样式） */
export function renderPerformersHTML(performers, sceneDate, ctx) {
	if (!performers || !performers.length) return '';
	const sorted = sortPerformers(performers, sceneDate);

	const items = sorted
		.map((p) => {
			const perf = p.performer;
			const name = perf.name || '';
			const avatarUrl = getPerformerAvatarUrl(perf, ctx);
			const age = calculateAgeAtScene(perf.birth_date, sceneDate);
			const bg = getPerformerAvatarBg(perf);
			const profileUrl = getPerformerUrl(perf.id, ctx);
			// 本地演员页是同文档 hash 跳转，不能新窗口；外站才 target=_blank。
			const linkAttrs = profileUrl.startsWith('#')
				? `href="${esc(profileUrl)}"`
				: `href="${esc(profileUrl)}" target="_blank" rel="noopener noreferrer"`;

			let tooltip = name;
			if (perf.country) tooltip += ` - ${perf.country}`;
			if (age !== null) tooltip += ` - 年龄：${age} 岁`;
			if (showsBreast(perf)) tooltip += ` - 胸型：${breastLabel(perf)}`;
			if (perf.is_favorite) tooltip += ' - ⭐收藏';

			const genderGlyph = perf.gender === 'FEMALE' ? '♀' : perf.gender === 'MALE' ? '♂' : '⚧';
			const breastHtml = showsBreast(perf)
				? `<span class="breast${breastKind(perf) === 'unknown' ? ' unknown' : ''}" title="胸型：${esc(breastLabel(perf))}">${breastMark(perf)}</span>`
				: '';
			const marks = [age !== null ? `${esc(age)}岁` : '', breastHtml].filter(Boolean).join(' ');

			const flagHtml = perf.country
				? `<img class="sdb-perf-flag" src="${esc(assetUrl(ctx, `${ctx.base}/flag/${String(perf.country).toLowerCase()}.svg`))}" alt="${esc(perf.country)}" loading="lazy" decoding="async">`
				: '';
			const favHtml = perf.is_favorite ? '<span class="sdb-perf-fav">⭐</span>' : '';
			const inner = avatarUrl
				? `<img src="${esc(avatarUrl)}" alt="${esc(name)}" loading="lazy" decoding="async">`
				: `<span class="fallback">${esc(name.charAt(0).toUpperCase() || '?')}</span>`;

			return `<a class="sdb-perf" ${linkAttrs} title="${esc(tooltip)}">
                        <span class="sdb-perf-avatar" style="background:${bg}">
                            ${inner}${favHtml}${flagHtml}
                        </span>
                        <span class="sdb-perf-name">${esc(name)}</span>
                        <span class="sdb-perf-marks"><span>${genderGlyph}</span>${marks}</span>
                    </a>`;
		})
		.join('');

	return `<div class="sdb-card-perfs">${items}</div>`;
}

// ---- 完整卡片 ----

/** 操作行里的一枚图标按钮 */
/** 卡片操作行图标：内联 SVG（不依赖 emoji 字体——容器/部分安卓 WebView 里 🔗🌐 会变豆腐块）。 */
export const ACTION_ICON = {
	play: '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M5 3.1v9.8L12.7 8 5 3.1Z" fill="currentColor"/></svg>',
	magnet: '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><circle cx="7" cy="7" r="4.4" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M10.3 10.3 14 14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
	globe: '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><circle cx="8" cy="8" r="5.6" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M2.6 8h10.8" stroke="currentColor" stroke-width="1.2"/><ellipse cx="8" cy="8" rx="2.5" ry="5.6" fill="none" stroke="currentColor" stroke-width="1.2"/></svg>',
	link: '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M6.6 9.4 9.4 6.6M6.2 4.5l1.2-1.2a2.9 2.9 0 0 1 4.1 4.1L10.3 8.6M5.7 7.4l-1.2 1.2a2.9 2.9 0 0 0 4.1 4.1l1.2-1.2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>',
	external: '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M9.2 3H13v3.8M13 3 7.4 8.6M11.4 9.8V12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5.6a1 1 0 0 1 1-1h2.2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
};

function actionButton(href, glyph, title, extraClass = '') {
	if (!href) return '';
	const attrs = href.startsWith('#')
		? `href="${esc(href)}"`
		: `href="${esc(href)}" target="_blank" rel="noopener noreferrer"`;
	return `<a class="sdb-act${extraClass ? ` ${extraClass}` : ''}" ${attrs} title="${esc(title)}" aria-label="${esc(title)}">${glyph}</a>`;
}

/**
 * 渲染一张卡片（docs/90 §15，照 MoviePilot 的 MediaCard/BackdropCard 视觉语言）。
 * 返回 `<div class="col-3" data-*>` 的 HTML 字符串；data-* 全保留（DOM 级过滤与调试依赖它们）。
 */
export function renderCardHTML(scene, ctx) {
	if (!scene) return '';
	const thumbUrl = getThumbnailUrl(scene, ctx);
	const thumb2x = thumbUrl ? thumbUrl.replace('maxheight=400', 'maxheight=800') : '';
	const totalSub = getTotalSubmissions(scene.fingerprints);
	const fpCount = scene.fingerprints ? scene.fingerprints.length : 0;
	const femaleCount = countFemalePerformers(scene.performers);
	const maleCount = (scene.performers || []).filter((p) => p.performer && p.performer.gender === 'MALE').length;
	const hasFemale = femaleCount > 0;
	// 其他性别演员（⚧）：与演员小字上的 ⚧ 同一口径，左上角标 ⚧N（♀/♂ 计数不变）
	const otherGenders = otherGenderPerformers(scene.performers);
	const otherNames = otherGenders.map((p) => p.name).filter(Boolean).join('、');

	const femaleNames = (scene.performers || [])
		.filter((p) => isFemale(p.performer))
		.map((p) => p.performer.name)
		.filter(Boolean);

	const durationStr = formatDuration(scene.duration);
	const dateStr = formatDate(scene.date);
	const sceneUrl = getSceneUrl(scene, ctx);
	const sceneAttrs = sceneUrl.startsWith('#')
		? `href="${esc(sceneUrl)}"`
		: `href="${esc(sceneUrl)}" target="_blank" rel="noopener noreferrer"`;
	const studioUrl = getStudioUrl(scene, ctx);
	const studioAttrs = studioUrl.startsWith('#')
		? `href="${esc(studioUrl)}"`
		: `href="${esc(studioUrl)}" target="_blank" rel="noopener noreferrer"`;

	// col-3 上的数据属性（保留旧代理的 dataset 口径）
	const colAttrs = [
		`class="col-3"`,
		`data-scene-id="${esc(scene.id)}"`,
		`data-fingerprint-count="${esc(fpCount)}"`,
		`data-total-submissions="${esc(totalSub)}"`,
		`data-performer-count="${esc(scene.performers ? scene.performers.length : 0)}"`,
		`data-female-performer-count="${esc(femaleCount)}"`,
		`data-has-female="${hasFemale ? 'true' : 'false'}"`,
		`data-has-natural="${hasNaturalBreast(scene.performers) ? 'true' : 'false'}"`,
		`data-has-fake="${hasFakeBreast(scene.performers) ? 'true' : 'false'}"`,
		`data-has-male="${hasMalePerformer(scene.performers) ? 'true' : 'false'}"`,
		`data-scene-title="${esc(scene.title || '')}"`,
		`data-studio-name="${esc(scene.studio ? String(scene.studio.name || '').replace(/\s+/g, '') : '')}"`,
		`data-female-names="${esc(JSON.stringify(femaleNames))}"`,
		`data-scene-date="${esc(scene.date || '')}"`,
	].join(' ');

	// 「在库」角标：resolveMap 命中才渲染，链接优先用该条目的本地播放地址
	const local = ctx.resolveMap ? ctx.resolveMap[scene.id] : null;
	const localHref = (local && (local.url || ctx.localUrl)) || '';

	// 角标：在库 → 女/男/跨性别演员数 → 指纹数（MP 的烟熏胶囊口径）
	const badges = [
		local ? `<a class="sdb-badge sdb-local-badge" href="${esc(localHref)}" target="_blank" rel="noopener noreferrer" title="已在本地库中，点击播放">在库</a>` : '',
		femaleCount > 0 ? `<span class="sdb-badge" title="主要女演员 ${femaleCount} 位"><span class="dot"></span>♀${femaleCount}</span>` : '',
		maleCount > 0 ? `<span class="sdb-badge" title="男演员 ${maleCount} 位"><span class="dot male"></span>♂${maleCount}</span>` : '',
		otherGenders.length
			? `<span class="sdb-badge trans" title="${esc(`其他性别演员 ${otherGenders.length} 位${otherNames ? `：${otherNames}` : ''}`)}"><span class="dot trans"></span>⚧${otherGenders.length}</span>`
			: '',
		fpCount > 0 ? `<span class="sdb-badge fp" title="指纹 ${fpCount} 条 · 提交 ${totalSub} 次">指纹 ${fpCount}</span>` : '',
		totalSub > 0 ? `<span class="sdb-badge sub" title="所有指纹的提交次数合计 ${totalSub} 次（与「提交数」排序同口径）">提交 ${totalSub}</span>` : '',
	].filter(Boolean).join('');

	const mediaInner = thumbUrl
		? `<img class="sdb-card-img" alt="${esc(scene.title || '')}" src="${esc(thumbUrl)}"${thumb2x ? ` srcset="${esc(thumb2x)} 2x"` : ''} loading="lazy" decoding="async">`
		: '<span class="sdb-card-ph">🎬</span>';

	// 卡底第二行：工作室（可压缩，太长自己吃省略号）+ 日期/时长（不可压缩，永远完整）。
	// 分隔点由 cards.css 用 ::before 生成，别在这里塞「·」文本——flex 会把独立分隔符当可压缩项。
	const metaParts = [
		scene.studio
			? `<a ${studioAttrs} title="${esc(`工作室：${scene.studio.name}`)}">${esc(scene.studio.name)}</a>`
			: '',
		dateStr ? `<span class="num">${esc(dateStr)}</span>` : '',
		durationStr ? `<span class="num sdb-card-meta-extra">${esc(durationStr)}</span>` : '',
	].filter(Boolean).join('');
	const codeHtml = scene.code ? `<span class="sdb-card-code" title="${esc(scene.code)}">${esc(scene.code)}</span>` : '';

	const keywords = buildSearchKeywords(scene, femaleNames);
	const magnetHref = ctx.searchLinks.magnetUrl && keywords.magnet
		? `${ctx.searchLinks.magnetUrl}${encodeURIComponent(keywords.magnet)}` : '';
	const globalHref = ctx.searchLinks.globalSearchUrl && keywords.global
		? `${ctx.searchLinks.globalSearchUrl}${encodeURIComponent(keywords.global)}` : '';

	// 外链只留一枚「链接」按钮（取第一条）：多个 favicon 在卡底会变成一堆认不出的字母，
	// 想看全部外链点进 StashDB 详情页即可（docs/90 §15）。
	const firstUrl = (scene.urls || [])
		.map((u) => (u && u.url ? String(u.url).trim() : ''))
		.find((url) => url) || '';
	const urlButton = firstUrl
		? actionButton(firstUrl, ACTION_ICON.link, `外部链接：${getDomainFromUrl(firstUrl)}`)
		: '';

	const actions = [
		local ? actionButton(localHref, ACTION_ICON.play, '本地已有，点击播放', 'local') : '',
		actionButton(magnetHref, ACTION_ICON.magnet, '磁力搜索'),
		actionButton(globalHref, ACTION_ICON.globe, '全局搜索'),
		urlButton,
		actionButton(sceneUrl, ACTION_ICON.external, '在 StashDB 打开'),
	].filter(Boolean).join('');

	const perfHtml = renderPerformersHTML(scene.performers, scene.date, ctx);

	return `<div ${colAttrs}>
            <article class="sdb-card">
                <div class="sdb-card-media">
                    <a class="sdb-card-media-link" ${sceneAttrs} tabindex="-1" aria-hidden="true">${mediaInner}</a>
                    <span class="sdb-card-scrim" aria-hidden="true"></span>
                    <div class="sdb-card-badges">${badges}</div>
                    <div class="sdb-card-bottom">
                        <a class="sdb-card-title" ${sceneAttrs} title="${esc(scene.title || '无标题')}">${esc(scene.title || '无标题')}</a>
                        <div class="sdb-card-meta">${metaParts}${codeHtml}</div>
                    </div>
                </div>
                ${perfHtml}
                <div class="sdb-card-actions">${actions}</div>
            </article>
        </div>`;
}
