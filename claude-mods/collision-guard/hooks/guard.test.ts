import { expect, mock, test } from 'claude-code/testing'

const F = '/home/u/shorts-bot/app/pipeline.py'   // в тестах на Linux; на Windows пути C:\\... работают так же

function world(on: any) {
  const disk: Record<string, { text: string; mtimeMs: number }> = { [F]: { text: 'v1', mtimeMs: 0 } }
  const w = { sid: 'chat-A', asked: [] as string[], answer: 'Да, менять', ran: 0, disk, logs: [] as string[] }
  const clock = mock.clock(on, { now: 10 * 60_000 })
  mock.store(on)
  on('session.id', () => ({ value: w.sid }))
  on('fs.stat', (_: any, e: any) => {
    const f = disk[e.path]
    return { value: f ? { kind: 'file', size: f.text.length, mtimeMs: f.mtimeMs, isLink: false } : { kind: 'other', size: 0, mtimeMs: 0, isLink: false } }
  })
  on('fs.read', (_: any, e: any) => ({ value: disk[e.path]?.text ?? '' }))
  on('ui.toast', () => ({ value: undefined }))
  on('ui.log', (_: any, e: any) => { w.logs.push(e.text); return { value: undefined } })
  // «инструмент»: правка пишет новый текст на диск
  on('tool.call', (_: any, e: any) => {
    if (e.tool === 'AskUserQuestion') {   // так $.ui.ask доходит до движка
      const q = e.questions[0].question
      w.asked.push(q)
      return { result: { questions: e.questions, answers: { [q]: w.answer } } }
    }
    w.ran++
    if (e.tool !== 'Read') disk[e.file_path] = { text: e.new_string ?? e.content, mtimeMs: clock.now() }
    return { result: {} }
  })
  return { w, clock }
}

const edit = ($: any, text: string) =>
  $.tool.call({ tool: 'Edit', file_path: F, old_string: 'x', new_string: text })

test('один чат правит свой файл — не спрашивает', async ($, on) => {
  const { w } = world(on)
  await $.tool.call({ tool: 'Read', file_path: F })
  await edit($, 'v2')
  await edit($, 'v3')
  expect(w.asked.length).toBe(0)
  expect(w.ran).toBe(3)
})

test('другой чат правил файл 5 мин назад — спрашивает; «Нет» — правки нет', async ($, on) => {
  const { w, clock } = world(on)
  await $.tool.call({ tool: 'Read', file_path: F })
  await edit($, 'v2')                       // чат A
  await clock.advance(5 * 60_000)
  w.sid = 'chat-B'
  await $.tool.call({ tool: 'Read', file_path: F })
  w.answer = 'Нет, не трогай'
  const r = await edit($, 'v3')             // чат B
  expect(w.asked.length).toBe(1)
  expect(w.asked[0]).toContain('другой чат правил')
  expect(String(r.deny ?? '')).toContain('не разрешил')
  expect(w.disk[F].text).toBe('v2')
})

test('«Да» — правка проходит и второй раз не спрашивает', async ($, on) => {
  const { w, clock } = world(on)
  await $.tool.call({ tool: 'Read', file_path: F })
  await edit($, 'v2')
  await clock.advance(60_000)
  w.sid = 'chat-B'
  await $.tool.call({ tool: 'Read', file_path: F })
  await edit($, 'v3')
  await edit($, 'v4')
  expect(w.asked.length).toBe(1)
  expect(w.disk[F].text).toBe('v4')
})

test('через 30+ минут после чужой правки — не спрашивает', async ($, on) => {
  const { w, clock } = world(on)
  await $.tool.call({ tool: 'Read', file_path: F })
  await edit($, 'v2')
  await clock.advance(31 * 60_000)
  w.sid = 'chat-B'
  await $.tool.call({ tool: 'Read', file_path: F })
  await edit($, 'v3')
  expect(w.asked.length).toBe(0)
})

test('чат без мода изменил файл после нашего чтения — спрашивает', async ($, on) => {
  const { w, clock } = world(on)
  await $.tool.call({ tool: 'Read', file_path: F })
  await clock.advance(2 * 60_000)
  w.disk[F] = { text: 'чужое', mtimeMs: clock.now() }   // правка мимо мода
  await edit($, 'v2')
  expect(w.asked.length).toBe(1)
  expect(w.asked[0]).toContain('изменился на диске')
})

test('автообновление переписало тем же текстом — не спрашивает', async ($, on) => {
  const { w, clock } = world(on)
  await $.tool.call({ tool: 'Read', file_path: F })
  await clock.advance(60_000)
  w.disk[F] = { text: 'v1', mtimeMs: clock.now() }
  await edit($, 'v2')
  expect(w.asked.length).toBe(0)
})

test('файлы вне shorts-bot не трогает', async ($, on) => {
  const { w } = world(on)
  const other = '/home/u/other/a.py'
  w.disk[other] = { text: 'a', mtimeMs: 0 }
  w.sid = 'chat-B'
  await $.tool.call({ tool: 'Edit', file_path: other, old_string: 'a', new_string: 'b' })
  expect(w.asked.length).toBe(0)
})
