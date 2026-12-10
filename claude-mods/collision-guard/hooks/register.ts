import type { EngineInterface as Engine, Register } from 'claude-code'

// Collision Guard для shorts-bot.
// Перед Edit/Write/NotebookEdit файла из shorts-bot спрашивает пользователя, если:
//  1) этот файл за последние 30 минут правил ДРУГОЙ чат (у которого тоже стоит этот мод) —
//     правки всех чатов пишутся в общий журнал $.store, он один на компьютер;
//  2) файл изменился на диске после того, как ЭТОТ чат его прочитал, и изменение свежее
//     (так ловятся и чаты без мода, и правки руками).
// Сравниваем содержимое, а не только время: автообновление бота перезаписывает файлы тем же
// текстом, и это не повод тревожить.

const WINDOW_MS = 30 * 60 * 1000
const SCOPE = /shorts-bot/i
const LOG = 'log'                       // путь → { sid, at, hash } — последняя правка любым чатом
const SEEN = (sid: string) => `seen:${sid}` // путь → { hash, ack? } — что видел этот чат
const YES = 'Да, менять'
const NO = 'Нет, не трогай'

type LogEntry = { sid: string; at: number; hash: string }
type Seen = { at: number; files: Record<string, { hash: string; ack?: string }> }

const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()

function fnv(text: string): string {
  let h = 0x811c9dc5
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return h.toString(16) + ':' + text.length
}

const ago = (ms: number) => `${Math.max(1, Math.round(ms / 60000))} мин назад`

async function content($: Engine, path: string): Promise<{ hash: string; mtimeMs: number } | undefined> {
  try {
    const st = await $.fs.stat(path)
    if (st.kind !== 'file' || st.size > 4 * 1024 * 1024) return undefined
    return { hash: fnv(await $.fs.read(path)), mtimeMs: st.mtimeMs }
  } catch {
    return undefined   // файла нет — новый, сталкиваться не с чем
  }
}

async function remember($: Engine, path: string, wrote: boolean) {
  const now = await $.clock.now()
  const sid: string = await $.session.id()
  const cur = await content($, path)
  if (!cur) return
  const key = norm(path)
  const seen: Seen = ((await $.store.get(SEEN(sid))) as Seen) ?? { at: now, files: {} }
  seen.files[key] = { ...seen.files[key], hash: cur.hash }
  seen.at = now
  await $.store.set(SEEN(sid), seen)
  if (wrote) {
    const log = ((await $.store.get(LOG)) as Record<string, LogEntry>) ?? {}
    for (const [k, v] of Object.entries(log)) if (now - v.at > WINDOW_MS) delete log[k]   // старое не храним
    log[key] = { sid, at: now, hash: cur.hash }
    await $.store.set(LOG, log)
  }
}

async function guard($: Engine, path: string): Promise<string | undefined> {
  if (!path || !SCOPE.test(path)) return undefined
  const cur = await content($, path)
  if (!cur) return undefined
  const now = await $.clock.now()
  const sid: string = await $.session.id()
  const key = norm(path)
  const log = ((await $.store.get(LOG)) as Record<string, LogEntry>) ?? {}
  const seen = ((await $.store.get(SEEN(sid))) as Seen | undefined)?.files[key]
  if (seen?.ack === cur.hash) return undefined   // про это самое содержимое уже спрашивали — разрешили

  const why: string[] = []
  const rec = log[key]
  if (rec && rec.sid !== sid && now - rec.at < WINDOW_MS)
    why.push(`другой чат правил его ${ago(now - rec.at)}`)
  if (seen && seen.hash !== cur.hash && now - cur.mtimeMs < WINDOW_MS)
    why.push(`файл изменился на диске ${ago(now - cur.mtimeMs)}, уже после того, как этот чат его прочитал`)
  if (!why.length) return undefined

  const name = path.replace(/\\/g, '/').split('/').slice(-2).join('/')
  let answer: string
  try {
    answer = await $.ui.ask(
      `Collision Guard: ${name} — ${why.join('; ')}. Можно затереть чужие правки. Всё равно менять?`,
      { header: 'Конфликт', options: [YES, NO] },
    )
  } catch {
    answer = NO   // спросить некого (окно закрыли, запуск без человека) — безопаснее не трогать
  }
  if (answer === YES) {
    const all: Seen = ((await $.store.get(SEEN(sid))) as Seen) ?? { at: now, files: {} }
    all.files[key] = { hash: seen?.hash ?? cur.hash, ack: cur.hash }
    await $.store.set(SEEN(sid), all)
    return undefined
  }
  $.ui.toast(`Не дал править ${name}: его недавно менял другой чат`)
  return `${$.plugin.name}: ${name} — ${why.join('; ')}. Пользователь не разрешил правку. ` +
    `Перечитай файл заново, покажи пользователю, что изменилось, и спроси, как совместить правки.`
}

export const register: Register = on => {
  on('tool.call', { tool: 'Edit' }, async ($, e, next) => {
    const deny = await guard($, e.file_path)
    if (deny) return { deny }
    const r = await next(e)
    if (r.deny === undefined && !r.isError && SCOPE.test(e.file_path)) await remember($, e.file_path, true)
    return r
  }).catch(($, e, next) => next(e))   // сбой самого мода не должен ломать правки

  on('tool.call', { tool: 'Write' }, async ($, e, next) => {
    const deny = await guard($, e.file_path)
    if (deny) return { deny }
    const r = await next(e)
    if (r.deny === undefined && !r.isError && SCOPE.test(e.file_path)) await remember($, e.file_path, true)
    return r
  }).catch(($, e, next) => next(e))

  on('tool.call', { tool: 'NotebookEdit' }, async ($, e, next) => {
    const deny = await guard($, e.notebook_path)
    if (deny) return { deny }
    const r = await next(e)
    if (r.deny === undefined && !r.isError && SCOPE.test(e.notebook_path)) await remember($, e.notebook_path, true)
    return r
  }).catch(($, e, next) => next(e))

  // что этот чат прочитал — от этого считаем «изменилось после чтения»
  on('tool.call', { tool: 'Read' }, async ($, e, next) => {
    const r = await next(e)
    if (r.deny === undefined && !r.isError && SCOPE.test(e.file_path)) await remember($, e.file_path, false)
    return r
  }).catch(($, e, next) => next(e))

  // старые записи чатов (больше суток) чистим при старте
  on('session.start', async ($, e, next) => {
    const r = await next(e)
    try {
      const now = await $.clock.now()
      for (const k of await $.store.keys()) {
        if (!k.startsWith('seen:')) continue
        const v = (await $.store.get(k)) as Seen | undefined
        if (!v || now - v.at > 24 * 3600 * 1000) await $.store.delete(k)
      }
    } catch {}
    return r
  })
}
