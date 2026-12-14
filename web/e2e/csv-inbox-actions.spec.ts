import { expect, test, type Page } from '@playwright/test'

function uniqueUser() {
  const stamp = Date.now().toString(36)
  return {
    username: `e2e_${stamp}`,
    email: `e2e_${stamp}@setaside.test`,
    password: 'setasidepass123',
  }
}

async function register(page: Page) {
  const user = uniqueUser()
  await page.goto('/register')
  await page.getByRole('heading', { name: 'Create account' }).waitFor()
  await page.getByLabel('Username').fill(user.username)
  await page.getByLabel('Email', { exact: true }).fill(user.email)
  await page.getByLabel('Confirm email').fill(user.email)
  await page.getByLabel('Password').fill(user.password)
  await page.getByRole('button', { name: 'Create account' }).click()
  await expect(page.getByRole('heading', { name: 'Dashboard' })).toBeVisible()
}

function candidate(opts: {
  id: string
  description: string
  amount: string
  categoryId: string
  status?: string
}) {
  return {
    id: opts.id,
    batch_id: 'batch-1',
    source: 'discover',
    fingerprint: opts.id,
    trans_date: '2026-08-02',
    post_date: '2026-08-03',
    amount: opts.amount,
    description: opts.description,
    merchant_key: opts.description.toLowerCase(),
    issuer_category: 'Supermarkets',
    status: opts.status ?? 'pending',
    match_kind: 'fuzzy',
    match_confidence: 'high',
    match_score: 80,
    match_reason: 'Amount within $1 · same day · similar payee',
    category_id: opts.categoryId,
    category_source: 'label',
    matched_transaction_id: 'manual-1',
    accepted_transaction_id: null,
    created_at: '2026-08-03T12:00:00Z',
    updated_at: '2026-08-03T12:00:00Z',
    matched_transaction: {
      id: 'manual-1',
      date: '2026-08-02',
      amount: '42.00',
      note: 'Costco',
      category_id: opts.categoryId,
      category_name: 'Groceries',
    },
  }
}

test('merge and keep both leave the inbox before the server answers', async ({
  page,
}) => {
  await register(page)
  const created = await page.evaluate(async () => {
    const token = localStorage.getItem('budget_desk_token')
    const headers = {
      Authorization: `Bearer ${token}`,
      'Content-Type': 'application/json',
    }
    const categoryRes = await fetch('http://127.0.0.1:8000/api/categories', {
      method: 'POST',
      headers,
      body: JSON.stringify({ kind: 'expense', name: 'Groceries' }),
    })
    const category = await categoryRes.json()
    await fetch('http://127.0.0.1:8000/api/transactions', {
      method: 'POST',
      headers,
      body: JSON.stringify({
        category_id: category.id,
        amount: '42.00',
        date: '2026-08-02',
        note: 'Weekend groceries',
      }),
    })
    return category.id as string
  })

  const rows = [
    candidate({
      id: 'row-merge',
      description: 'COSTCO WHSE #123',
      amount: '42.18',
      categoryId: created,
    }),
    candidate({
      id: 'row-keep',
      description: 'TRADER JOE #456',
      amount: '18.40',
      categoryId: created,
    }),
    candidate({
      id: 'row-fail',
      description: 'SHELL OIL #9',
      amount: '38.10',
      categoryId: created,
    }),
  ]
  const release: Record<string, () => void> = {}
  const held = (id: string) =>
    new Promise<void>((resolve) => {
      release[id] = resolve
    })

  await page.route('**/api/imports/**', async (route) => {
    const request = route.request()
    if (request.method() === 'OPTIONS') {
      await route.continue()
      return
    }
    const url = request.url()
    if (url.endsWith('/api/imports/inbox') && request.method() === 'GET') {
      const pending = rows.filter((row) => row.status === 'pending')
      await route.fulfill({
        json: { items: pending, total: pending.length },
      })
      return
    }
    const action = /\/candidates\/([^/]+)\/(merge|accept|skip)$/.exec(url)
    if (action && request.method() === 'POST') {
      const id = action[1]
      await held(id)
      const row = rows.find((item) => item.id === id)
      if (id === 'row-fail') {
        await route.fulfill({
          status: 400,
          json: {
            detail:
              'That tracker entry is already linked to a different imported row',
          },
        })
        return
      }
      if (row) row.status = action[2] === 'merge' ? 'merged' : 'accepted'
      await route.fulfill({ json: row ?? { id } })
      return
    }
    await route.continue()
  })

  await page.goto('/tracker')
  const mergeRow = page.getByRole('row', { name: /COSTCO WHSE #123/ })
  const keepRow = page.getByRole('row', { name: /TRADER JOE #456/ })
  const failRow = page.getByRole('row', { name: /SHELL OIL #9/ })
  await expect(mergeRow).toBeVisible()
  await expect(keepRow).toBeVisible()
  await expect(failRow).toBeVisible()
  await expect(page.getByText('Weekend groceries')).toBeVisible()

  await page.evaluate(() => {
    const mark = () => {
      if (document.body.innerText.includes('Loading…')) {
        ;(window as unknown as { __sawLoading: boolean }).__sawLoading = true
      }
    }
    ;(window as unknown as { __sawLoading: boolean }).__sawLoading = false
    new MutationObserver(mark).observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true,
    })
  })

  const mergeClick = mergeRow.getByRole('button', { name: 'Merge' }).click()
  await expect(mergeRow).toHaveCount(0)
  await expect.poll(() => Boolean(release['row-merge'])).toBe(true)
  // The next row is still clickable while Merge has not answered.
  const keepClick = keepRow.getByRole('button', { name: 'Keep both' }).click()
  await expect(keepRow).toHaveCount(0)
  await expect.poll(() => Boolean(release['row-keep'])).toBe(true)
  expect(
    await page.evaluate(
      () => (window as unknown as { __sawLoading: boolean }).__sawLoading,
    ),
  ).toBe(false)
  await expect(page.getByText('Weekend groceries')).toBeVisible()
  await expect(failRow).toBeVisible()

  release['row-merge']()
  release['row-keep']()
  await mergeClick
  await keepClick
  await expect(mergeRow).toHaveCount(0)
  await expect(keepRow).toHaveCount(0)

  const failClick = failRow.getByRole('button', { name: 'Merge' }).click()
  await expect(failRow).toHaveCount(0)
  await expect.poll(() => Boolean(release['row-fail'])).toBe(true)
  release['row-fail']()
  await failClick
  await expect(
    page.getByText(
      'That tracker entry is already linked to a different imported row',
    ),
  ).toBeVisible()
  await expect(failRow).toBeVisible()
  await expect(mergeRow).toHaveCount(0)
  await expect(keepRow).toHaveCount(0)
})
