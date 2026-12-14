import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import * as importApi from '../api/imports'
import { ApiError } from '../api/client'
import { formatUsd } from '../lib/format'
import type { Category, ImportCandidate, ImportPreview } from '../types/api'

function suggestionHint(row: ImportCandidate, selectedId: string) {
  if (!row.category_id || selectedId !== row.category_id) return null
  if (row.category_source === 'issuer') return 'From similar purchases'
  if (row.category_source === 'label') return 'Guess from bank label'
  return 'From last time'
}

function duplicateLabel(level: ImportCandidate['match_confidence']) {
  if (level === 'high') return 'Very likely'
  if (level === 'medium') return 'Likely'
  return 'Possible'
}

function exactRowKey(row: { trans_date: string; amount: string; description: string }) {
  return `${row.trans_date}|${row.amount}|${row.description}`
}

function inRange(iso: string, from: string, to: string) {
  if (from && iso < from) return false
  if (to && iso > to) return false
  return true
}

const SYNC_DELAY_MS = 40

function focusImportNeighbor(from: HTMLElement | null) {
  const row = from?.closest('tr')
  const neighbor =
    (row?.nextElementSibling as HTMLElement | null) ??
    (row?.previousElementSibling as HTMLElement | null)
  const button = neighbor?.querySelector('button')
  if (button instanceof HTMLElement) button.focus({ preventScroll: true })
}

function insertByOrder(
  items: ImportCandidate[],
  row: ImportCandidate,
  order: string[],
) {
  if (items.some((item) => item.id === row.id)) return items
  const rank = order.indexOf(row.id)
  const next = items.slice()
  if (rank < 0) {
    next.unshift(row)
    return next
  }
  const at = next.findIndex((item) => {
    const itemRank = order.indexOf(item.id)
    return itemRank < 0 || itemRank > rank
  })
  next.splice(at < 0 ? next.length : at, 0, row)
  return next
}

export function CsvImportPanel({
  categories,
  onLedgerChange,
}: {
  categories: Category[]
  onLedgerChange: () => void
}) {
  const expenseCats = useMemo(
    () => categories.filter((c) => c.kind === 'expense' && !c.archived),
    [categories],
  )

  const [file, setFile] = useState<File | null>(null)
  const [fileKey, setFileKey] = useState(0)
  const [preview, setPreview] = useState<ImportPreview | null>(null)
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [inbox, setInbox] = useState<ImportCandidate[]>([])
  const [categoryById, setCategoryById] = useState<Record<string, string>>({})
  const [lastCategory, setLastCategory] = useState('')
  const touchedIds = useRef(new Set<string>())
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const alive = useRef(true)
  const orderRef = useRef<string[]>([])
  const pendingIds = useRef(new Set<string>())
  const hiddenIds = useRef(new Set<string>())
  const ledgerDirty = useRef(false)
  const syncTimer = useRef<number | null>(null)
  const refreshGen = useRef(0)
  const onLedgerChangeRef = useRef(onLedgerChange)
  onLedgerChangeRef.current = onLedgerChange

  const seedCategories = useCallback(
    (items: ImportCandidate[]) => {
      setCategoryById((prev) => {
        const keep = new Set(items.map((item) => item.id))
        const next: Record<string, string> = {}
        for (const [id, value] of Object.entries(prev)) {
          if (keep.has(id)) next[id] = value
        }
        for (const item of items) {
          if (touchedIds.current.has(item.id)) {
            if (!next[item.id]) {
              next[item.id] =
                item.category_id || lastCategory || expenseCats[0]?.id || ''
            }
            continue
          }
          if (item.category_id) {
            next[item.id] = item.category_id
          } else if (!next[item.id]) {
            next[item.id] = lastCategory || expenseCats[0]?.id || ''
          }
        }
        return next
      })
    },
    [expenseCats, lastCategory],
  )

  const seedRef = useRef(seedCategories)
  seedRef.current = seedCategories

  const loadInbox = useCallback(async (opts?: { background?: boolean }) => {
    const gen = ++refreshGen.current
    try {
      const list = await importApi.listImportInbox()
      if (!alive.current || gen !== refreshGen.current) return
      orderRef.current = list.items.map((item) => item.id)
      for (const id of [...hiddenIds.current]) {
        if (!list.items.some((item) => item.id === id)) hiddenIds.current.delete(id)
      }
      setInbox(list.items.filter((item) => !hiddenIds.current.has(item.id)))
      seedRef.current(list.items)
      if (!opts?.background) setError(null)
    } catch (e) {
      if (!alive.current || gen !== refreshGen.current) return
      setError(e instanceof ApiError ? e.detail : 'Failed to load import inbox')
    }
  }, [])

  const scheduleSync = useCallback(() => {
    if (syncTimer.current != null) window.clearTimeout(syncTimer.current)
    syncTimer.current = window.setTimeout(() => {
      syncTimer.current = null
      if (!alive.current) return
      if (pendingIds.current.size > 0) {
        scheduleSync()
        return
      }
      const refreshLedger = ledgerDirty.current
      ledgerDirty.current = false
      void loadInbox({ background: true })
      if (refreshLedger) onLedgerChangeRef.current()
    }, SYNC_DELAY_MS)
  }, [loadInbox])

  useEffect(() => {
    alive.current = true
    void loadInbox()
    return () => {
      alive.current = false
      if (syncTimer.current != null) window.clearTimeout(syncTimer.current)
    }
  }, [loadInbox])

  const rangedCount = useMemo(() => {
    if (!preview) return 0
    const seen = new Set<string>()
    let count = 0
    for (const row of preview.rows) {
      if (!inRange(row.trans_date, dateFrom, dateTo)) continue
      const key = exactRowKey(row)
      if (seen.has(key)) continue
      seen.add(key)
      count += 1
    }
    return count
  }, [preview, dateFrom, dateTo])

  async function onPickFile(next: File | null) {
    setFile(next)
    setPreview(null)
    setError(null)
    if (!next) return
    setBusy(true)
    try {
      const parsed = await importApi.previewImport(next)
      setPreview(parsed)
      setDateFrom(parsed.date_min ?? '')
      setDateTo(parsed.date_max ?? '')
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : 'Could not read that CSV')
    } finally {
      setBusy(false)
    }
  }

  async function onCommit() {
    if (!file || !dateFrom || !dateTo) return
    setBusy(true)
    setError(null)
    try {
      const result = await importApi.commitImport(file, dateFrom, dateTo)
      refreshGen.current += 1
      orderRef.current = result.inbox.items.map((item) => item.id)
      for (const id of [...hiddenIds.current]) {
        if (!result.inbox.items.some((item) => item.id === id)) {
          hiddenIds.current.delete(id)
        }
      }
      setInbox(
        result.inbox.items.filter((item) => !hiddenIds.current.has(item.id)),
      )
      seedCategories(result.inbox.items)
      const batch = result.batch
      const bits = [
        `${batch.imported_count} row${batch.imported_count === 1 ? '' : 's'} added to the inbox`,
      ]
      if (batch.skipped_payment_count) {
        bits.push(`${batch.skipped_payment_count} card payment(s) skipped`)
      }
      if (batch.skipped_duplicate_count) {
        const n = batch.skipped_duplicate_count
        bits.push(
          `${n} exact duplicate${n === 1 ? '' : 's'} skipped`,
        )
      }
      if (batch.skipped_out_of_range_count) {
        bits.push(`${batch.skipped_out_of_range_count} outside the date range`)
      }
      setPreview(null)
      setFile(null)
      setFileKey((k) => k + 1)
      setError(null)
      setNotice(bits.join('. ') + '.')
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : 'Import failed')
    } finally {
      setBusy(false)
    }
  }

  function categoryFor(id: string) {
    return categoryById[id] || lastCategory || expenseCats[0]?.id || ''
  }

  // Hide the row before the server answers. Merge and Keep both used to stay
  // put until the inbox and the tracker had both reloaded.
  async function resolveRow(
    row: ImportCandidate,
    button: HTMLElement | null,
    run: () => Promise<unknown>,
    opts: { ledger: boolean; failure: string; onSuccess?: () => void },
  ) {
    if (pendingIds.current.has(row.id)) return
    focusImportNeighbor(button)
    pendingIds.current.add(row.id)
    hiddenIds.current.add(row.id)
    setInbox((items) => items.filter((item) => item.id !== row.id))
    setError(null)
    try {
      await run()
      pendingIds.current.delete(row.id)
      if (!alive.current) return
      touchedIds.current.delete(row.id)
      opts.onSuccess?.()
      if (opts.ledger) ledgerDirty.current = true
      scheduleSync()
    } catch (e) {
      pendingIds.current.delete(row.id)
      hiddenIds.current.delete(row.id)
      if (!alive.current) return
      setInbox((items) => insertByOrder(items, row, orderRef.current))
      setError(e instanceof ApiError ? e.detail : opts.failure)
    }
  }

  function onAccept(row: ImportCandidate, button: HTMLElement | null) {
    const categoryId = categoryFor(row.id)
    if (!categoryId) {
      setError('Create an expense category before accepting imported charges.')
      return
    }
    void resolveRow(
      row,
      button,
      () => importApi.acceptImport(row.id, categoryId),
      {
        ledger: true,
        failure: 'Could not accept that row',
        onSuccess: () => setLastCategory(categoryId),
      },
    )
  }

  function onSkip(row: ImportCandidate, button: HTMLElement | null) {
    void resolveRow(row, button, () => importApi.skipImport(row.id), {
      ledger: false,
      failure: 'Could not skip that row',
    })
  }

  function onMerge(row: ImportCandidate, button: HTMLElement | null) {
    void resolveRow(
      row,
      button,
      () => importApi.mergeImport(row.id, row.matched_transaction?.id),
      { ledger: true, failure: 'Could not merge that row' },
    )
  }

  const sourceLabel =
    preview?.source === 'discover'
      ? 'Discover'
      : preview?.source
        ? preview.source
        : null

  return (
    <div className="panel stack">
      <h3 className="section-title">Import statement</h3>
      <p className="muted">
        Upload a Discover CSV, pick the transaction dates to bring in, then
        review each charge. An identical line (same date, amount, and
        description) is skipped. A charge that only resembles something you
        already logged stays in the inbox with a likelihood score, so you can
        merge it or keep both. That includes a rounded amount, and a pre-tip
        total at the same place when the posted charge is about 15–30% higher.
        Repeat merchants start in the category you used
        last time. New payees can pick up that category from similar Discover
        labels (Supermarkets → Groceries, Fuel → Gas) — change it if this one
        is different. Card payments are skipped (those are transfers). Nothing
        hits the tracker until you accept or merge it.
      </p>

      <div className="inline-form wrap">
        <label className="grow">
          CSV file
          <input
            key={fileKey}
            type="file"
            accept=".csv,text/csv"
            onChange={(e) => void onPickFile(e.target.files?.[0] ?? null)}
            disabled={busy}
          />
        </label>
      </div>

      {preview && (
        <div className="import-preview stack">
          <p className="status-chip">
            {sourceLabel} · {preview.importable_count} purchases/credits ·{' '}
            {preview.payment_count} payment{preview.payment_count === 1 ? '' : 's'} skipped
          </p>
          {preview.date_min && preview.date_max && (
            <p className="muted">
              File covers {preview.date_min} to {preview.date_max} (transaction
              date).
            </p>
          )}
          <div className="inline-form wrap">
            <label>
              From
              <input
                type="date"
                min={preview.date_min ?? undefined}
                max={preview.date_max ?? undefined}
                value={dateFrom}
                onChange={(e) => setDateFrom(e.target.value)}
              />
            </label>
            <label>
              To
              <input
                type="date"
                min={preview.date_min ?? undefined}
                max={preview.date_max ?? undefined}
                value={dateTo}
                onChange={(e) => setDateTo(e.target.value)}
              />
            </label>
            <button
              type="button"
              className="btn primary"
              onClick={() => void onCommit()}
              disabled={busy || rangedCount === 0}
            >
              {busy ? 'Importing…' : `Review ${rangedCount} in inbox`}
            </button>
          </div>
          {preview.warnings.map((w) => (
            <p key={w} className="muted">
              {w}
            </p>
          ))}
        </div>
      )}

      {notice && <p className="status-chip">{notice}</p>}
      {error && <p className="form-error">{error}</p>}

      {inbox.length === 0 ? (
        <p className="muted">
          Inbox is empty. Imported rows wait here until you accept, merge, or
          skip them.
        </p>
      ) : (
        <div className="table-wrap import-inbox-wrap">
          <table className="data-table compact import-inbox">
            <thead>
              <tr>
                <th>Date</th>
                <th>Description</th>
                <th className="num">Amount</th>
                <th>Category</th>
                <th>Likelihood</th>
                <th className="actions">Actions</th>
              </tr>
            </thead>
            <tbody>
              {inbox.map((row) => {
                const match = row.matched_transaction
                const isCredit = Number(row.amount) < 0
                const hint = suggestionHint(row, categoryFor(row.id))
                return (
                  <tr key={row.id}>
                    <td>{row.trans_date}</td>
                    <td className="import-desc">
                      <div className="import-clip">
                        <span className="import-desc-text" title={row.description}>
                          {row.description}
                        </span>
                        {row.issuer_category && (
                          <span className="muted import-desc-meta">
                            Bank label: {row.issuer_category}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className={`num${isCredit ? ' warn-text' : ''}`}>
                      {formatUsd(row.amount)}
                      {isCredit ? ' credit' : ''}
                    </td>
                    <td className="import-category">
                      <select
                        value={categoryFor(row.id)}
                        onChange={(e) => {
                          touchedIds.current.add(row.id)
                          setCategoryById((m) => ({
                            ...m,
                            [row.id]: e.target.value,
                          }))
                        }}
                        disabled={expenseCats.length === 0}
                        aria-label={`Category for ${row.description}`}
                      >
                        {expenseCats.length === 0 ? (
                          <option value="">No expense categories</option>
                        ) : (
                          expenseCats.map((c) => (
                            <option key={c.id} value={c.id}>
                              {c.name}
                            </option>
                          ))
                        )}
                      </select>
                      {hint ? (
                        <span className="muted import-category-hint">
                          {hint}
                        </span>
                      ) : null}
                    </td>
                    <td className="import-match">
                      {match ? (
                        <div className="import-clip">
                          <div
                            className="import-dup-meter"
                            role="meter"
                            aria-valuemin={0}
                            aria-valuemax={100}
                            aria-valuenow={row.match_score ?? 0}
                            aria-label={`${duplicateLabel(row.match_confidence)} duplicate. ${row.match_reason ?? ''}`}
                          >
                            <span className="import-dup-track" aria-hidden="true">
                              <span
                                className={`import-dup-fill ${row.match_confidence ?? 'low'}`}
                                style={{ width: `${row.match_score ?? 0}%` }}
                              />
                            </span>
                            <span
                              className={`import-dup-label ${row.match_confidence ?? 'low'}`}
                            >
                              {duplicateLabel(row.match_confidence)}
                            </span>
                            {row.match_score != null && (
                              <span className="muted import-dup-score">
                                {row.match_score}
                              </span>
                            )}
                          </div>
                          {row.match_reason && (
                            <span className="muted import-dup-reason">
                              {row.match_reason}
                            </span>
                          )}
                          <span
                            className="muted import-dup-detail"
                            title={[
                              match.category_name,
                              formatUsd(match.amount),
                              match.date,
                              match.note,
                            ]
                              .filter(Boolean)
                              .join(' · ')}
                          >
                            {match.category_name} {formatUsd(match.amount)} on{' '}
                            {match.date}
                            {match.note ? ` (${match.note})` : ''}
                          </span>
                        </div>
                      ) : (
                        <span className="muted">New</span>
                      )}
                    </td>
                    <td className="actions">
                      <div className="inline-edit">
                        {match ? (
                          <>
                            <button
                              type="button"
                              className="btn tiny primary"
                              onClick={(e) => onMerge(row, e.currentTarget)}
                            >
                              Merge
                            </button>
                            <button
                              type="button"
                              className="btn tiny"
                              disabled={!categoryFor(row.id)}
                              onClick={(e) => onAccept(row, e.currentTarget)}
                            >
                              Keep both
                            </button>
                          </>
                        ) : (
                          <button
                            type="button"
                            className="btn tiny primary"
                            disabled={!categoryFor(row.id)}
                            onClick={(e) => onAccept(row, e.currentTarget)}
                          >
                            Accept
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn tiny ghost"
                          onClick={(e) => onSkip(row, e.currentTarget)}
                        >
                          Skip
                        </button>
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
