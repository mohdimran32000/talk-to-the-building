import { test, expect, type Locator, type Page } from '@playwright/test'

// Building tick boxes on the chat screen. Nothing here assumes which buildings the account
// has: every test reads the boxes from the screen (the API's list) and works with that many.
// Run by hand against the local servers (backend 8001, frontend 5173):
//   npx playwright test e2e/buildings.spec.ts

const TEST_EMAIL = 'test@test.com'
const TEST_PASSWORD = 'supabase123'

const picker = (page: Page) => page.getByTestId('building-picker')
const boxes = (page: Page) => picker(page).getByRole('checkbox')
const sendButton = (page: Page) => page.getByRole('button', { name: 'Send' })
const messageBox = (page: Page) => page.getByPlaceholder('Type a message...')

/** Sign in, forget any remembered building choice, and wait for the tick boxes. */
async function openChat(page: Page) {
  await page.goto('/login')
  await page.getByLabel('Email').fill(TEST_EMAIL)
  await page.getByLabel('Password').fill(TEST_PASSWORD)
  await page.getByRole('button', { name: 'Sign In' }).click()
  await expect(page.getByRole('button', { name: '+ New Chat' })).toBeVisible({ timeout: 15000 })
  await page.evaluate(() => window.localStorage.removeItem('lastBuildings'))
  await page.reload()
  await expect(boxes(page).first()).toBeVisible({ timeout: 15000 })
}

/** The tick state of every box, in screen order. */
async function ticks(page: Page): Promise<boolean[]> {
  const all = boxes(page)
  const n = await all.count()
  const out: boolean[] = []
  for (let i = 0; i < n; i++) out.push(await all.nth(i).isChecked())
  return out
}

/** Set every box to the wanted state. */
async function setTicks(page: Page, wanted: boolean[]) {
  const all = boxes(page)
  for (let i = 0; i < wanted.length; i++) {
    const box: Locator = all.nth(i)
    if ((await box.isChecked()) !== wanted[i]) await box.setChecked(wanted[i])
  }
}

/** First building ticked, all the others not (with one building: that one ticked). */
async function firstOnly(page: Page): Promise<boolean[]> {
  const n = await boxes(page).count()
  return Array.from({ length: n }, (_, i) => i === 0)
}

test.describe('Chat: building tick boxes', () => {
  test.describe.configure({ mode: 'serial' })

  test('1. unticking everything disables Send and shows "tick a building"', async ({ page }) => {
    await openChat(page)
    const n = await boxes(page).count()
    await setTicks(page, Array(n).fill(false))

    await messageBox(page).fill('anything')
    await expect(sendButton(page)).toBeDisabled()
    await expect(page.getByTestId('send-hint')).toHaveText('tick a building')
    // the upload button is blocked with the same hint
    await expect(page.getByTestId('upload-hint')).toHaveText('tick a building')
  })

  test('2. ticking one building enables Send', async ({ page }) => {
    await openChat(page)
    const n = await boxes(page).count()
    await setTicks(page, Array(n).fill(false))
    await messageBox(page).fill('anything')
    await expect(sendButton(page)).toBeDisabled()

    await boxes(page).first().check()
    await expect(sendButton(page)).toBeEnabled()
    await expect(page.getByTestId('send-hint')).toHaveCount(0)
  })

  test('3. after the first answer the boxes are disabled', async ({ page }) => {
    test.setTimeout(90000)
    await openChat(page)
    const wanted = await firstOnly(page)
    await setTicks(page, wanted)

    const msg = `Say exactly: ok ${Date.now()}`
    await messageBox(page).fill(msg)
    await sendButton(page).click()
    // the text also appears in the sidebar as the thread title, so the bubble is nth(1)
    await expect(page.getByText(msg).nth(1)).toBeVisible({ timeout: 5000 })

    const all = boxes(page)
    const n = await all.count()
    for (let i = 0; i < n; i++) await expect(all.nth(i)).toBeDisabled()

    // answer finished: still locked, still the same choice, and the screen says why
    await expect(messageBox(page)).toBeEnabled({ timeout: 60000 })
    for (let i = 0; i < n; i++) await expect(all.nth(i)).toBeDisabled()
    expect(await ticks(page)).toEqual(wanted)
    await expect(picker(page).getByText(/fixed once a chat has a message/)).toBeVisible()

    // opening the chat again later shows its own choice, locked
    await page.reload()
    await expect(boxes(page).first()).toBeVisible({ timeout: 15000 })
    await page.getByText(msg).first().click()
    await expect(page.getByText(msg).nth(1)).toBeVisible({ timeout: 10000 })
    for (let i = 0; i < n; i++) await expect(all.nth(i)).toBeDisabled()
    expect(await ticks(page)).toEqual(wanted)
  })

  test('4. a new chat starts with the last choice', async ({ page }) => {
    await openChat(page)
    const wanted = await firstOnly(page)
    await setTicks(page, wanted)

    // "+ New Chat" opens a thread that starts from the last choice, boxes still free
    await page.getByRole('button', { name: '+ New Chat' }).click()
    await expect.poll(() => ticks(page)).toEqual(wanted)
    const all = boxes(page)
    const n = await all.count()
    for (let i = 0; i < n; i++) await expect(all.nth(i)).toBeEnabled()

    // and so does the chat screen after a fresh page load (the chat the first message will create)
    await page.reload()
    await expect(boxes(page).first()).toBeVisible({ timeout: 15000 })
    await expect.poll(() => ticks(page)).toEqual(wanted)
  })

  test('5. a choice made on an empty chat is kept on that chat', async ({ page }) => {
    await openChat(page)
    const n = await boxes(page).count()
    await setTicks(page, Array(n).fill(false))
    await page.getByRole('button', { name: '+ New Chat' }).click()

    // change the choice on the new, empty chat: tick only the last building
    // (with a single building that one is ticked for you, so untick it instead)
    const wanted = n === 1 ? [false] : Array.from({ length: n }, (_, i) => i === n - 1)
    await setTicks(page, wanted)
    await expect(page.getByTestId('send-hint')).toHaveCount(wanted.some(Boolean) ? 0 : 1)

    // the choice lives on the thread: after a reload, opening it shows the same boxes
    await page.reload()
    await expect(boxes(page).first()).toBeVisible({ timeout: 15000 })
    await page.locator('.overflow-y-auto > div').first().click()
    await expect.poll(() => ticks(page)).toEqual(wanted)
  })

  test('6. while a choice is being saved, Send and the boxes wait', async ({ page }) => {
    await openChat(page)
    const n = await boxes(page).count()
    await setTicks(page, await firstOnly(page))
    await page.getByRole('button', { name: '+ New Chat' }).click()
    await messageBox(page).fill('anything')
    await expect(sendButton(page)).toBeEnabled()

    // hold the thread's PATCH until the screen has been checked
    let release: () => void = () => {}
    const held = new Promise<void>((resolve) => { release = resolve })
    await page.route('**/api/threads/*', async (route) => {
      if (route.request().method() !== 'PATCH') return route.continue()
      await held
      await route.continue()
    })
    // change the choice: the last building (with one building, untick and tick it again)
    const target = n === 1 ? boxes(page).first() : boxes(page).nth(n - 1)
    await target.setChecked(!(await target.isChecked()))
    await expect(sendButton(page)).toBeDisabled()
    await expect(page.getByTestId('send-hint')).toHaveText('saving buildings...')
    for (let i = 0; i < n; i++) await expect(boxes(page).nth(i)).toBeDisabled()

    release()
    await expect(page.getByTestId('send-hint')).not.toHaveText('saving buildings...')
    for (let i = 0; i < n; i++) await expect(boxes(page).nth(i)).toBeEnabled()
    await page.unroute('**/api/threads/*')
  })
})
