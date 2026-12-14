import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import * as budgetsApi from '../api/budgets'
import * as categoriesApi from '../api/categories'
import { ApiError } from '../api/client'
import * as txApi from '../api/transactions'
import { CsvImportPanel } from '../components/CsvImportPanel'
import { IncomeEstimatePanel } from '../components/IncomeEstimatePanel'
import { NoteAutocomplete } from '../components/NoteAutocomplete'
import { VirtualizedTransactionList } from '../components/VirtualizedTransactionList'
import {
  RecurringPrompt,
  type RecurringPromptDraft,
} from '../components/RecurringPrompt'
import { RecurringSchedulesPanel } from '../components/RecurringSchedulesPanel'
import { SavingsBucketsGuide } from '../components/SavingsBucketsGuide'
import { formatUsd, todayISO, toMoneyString } from '../lib/format'
import { isSavingsBucket } from '../lib/savings'
import type {
  Category,
  CategoryKind,
  NoteSuggestion,
  SortDir,
  Transaction,
  TransactionSortBy,
} from '../types/api'

const PAGE_SIZE = 100

export function TrackerPage() {
  const [categories, setCategories] = useState<Category[]>([])
  const [items, setItems] = useState<Transaction[]>([])
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [q, setQ] = useState('')
  const [kind, setKind] = useState<CategoryKind | ''>('')
  const [categoryId, setCategoryId] = useState('')
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [sortBy, setSortBy] = useState<TransactionSortBy>('date')
  const [sortDir, setSortDir] = useState<SortDir>('desc')

  const [editingId, setEditingId] = useState<string | null>(null)
  const [formKind, setFormKind] = useState<CategoryKind>('expense')
  const [formCategory, setFormCategory] = useState('')
  const [formAmount, setFormAmount] = useState('')
  const [formDate, setFormDate] = useState(todayISO())
  const [formNote, setFormNote] = useState('')
  const [noteHint, setNoteHint] = useState<NoteSuggestion | null>(null)
  const [saving, setSaving] = useState(false)
  const [recurringPrompt, setRecurringPrompt] =
    useState<RecurringPromptDraft | null>(null)
  const [schedulesKey, setSchedulesKey] = useState(0)
  /** Savings category id, or empty when this expense is paid from income. */
  const [payFromId, setPayFromId] = useState('')
  const payFromTouchedRef = useRef(false)
  const [fundingTick, setFundingTick] = useState(0)

  const filteredCats = useMemo(() => {
    const active = categories.filter((c) => c.kind === formKind && !c.archived)
    // Keep the current selection visible while editing, even if archived.
    if (formCategory && !active.some((c) => c.id === formCategory)) {
      const current = categories.find((c) => c.id === formCategory)
      if (current && current.kind === formKind) {
        return [current, ...active]
      }
    }
    return active
  }, [categories, formKind, formCategory])

  const savingsBuckets = useMemo(() => {
    const active = categories.filter((c) => isSavingsBucket(c) && !c.archived)
    if (payFromId && !active.some((c) => c.id === payFromId)) {
      const current = categories.find((c) => c.id === payFromId)
      if (current && isSavingsBucket(current)) return [current, ...active]
    }
    return active
  }, [categories, payFromId])

  const filterCats = useMemo(
    () =>
      kind
        ? categories.filter((c) => c.kind === kind)
        : categories,
    [categories, kind],
  )

  const selectedSavings = useMemo(
    () => categories.find((c) => c.id === formCategory && c.kind === 'savings'),
    [categories, formCategory],
  )
  const selectedSavingsIsBucket =
    !selectedSavings || isSavingsBucket(selectedSavings)

  const loadGen = useRef(0)
  const load = useCallback(async (mode?: 'silent') => {
    const silent = mode === 'silent'
    const gen = ++loadGen.current
    if (!silent) {
      setLoading(true)
      setError(null)
    }
    try {
      const list = await txApi.listTransactions({
        q: q || undefined,
        kind: kind || undefined,
        category_id: categoryId || undefined,
        date_from: dateFrom || undefined,
        date_to: dateTo || undefined,
        sort_by: sortBy,
        sort_dir: sortDir,
        limit: PAGE_SIZE,
        offset,
      })
      if (gen !== loadGen.current) return
      setItems(list.items)
      setTotal(list.total)
    } catch (e) {
      if (gen !== loadGen.current) return
      setError(e instanceof ApiError ? e.detail : 'Failed to load transactions')
    } finally {
      if (gen === loadGen.current) setLoading(false)
    }
  }, [q, kind, categoryId, dateFrom, dateTo, sortBy, sortDir, offset])

  useEffect(() => {
    void categoriesApi.listCategories({ include_archived: true }).then(setCategories)
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    if (formKind !== 'expense' || !formCategory || !formDate || editingId) {
      return
    }
    const match = /^(\d{4})-(\d{2})/.exec(formDate)
    if (!match) return
    let cancelled = false
    void budgetsApi
      .getExpenseFunding(Number(match[1]), Number(match[2]), formCategory)
      .then((row) => {
        if (cancelled || payFromTouchedRef.current) return
        setPayFromId(row.funded_by_category_id ?? '')
      })
      .catch(() => {
        if (!cancelled && !payFromTouchedRef.current) setPayFromId('')
      })
    return () => {
      cancelled = true
    }
  }, [formKind, formCategory, formDate, editingId, fundingTick])

  useEffect(() => {
    if (!filteredCats.length) {
      if (formCategory) setFormCategory('')
      return
    }
    if (!filteredCats.some((c) => c.id === formCategory)) {
      setFormCategory(filteredCats[0].id)
    }
  }, [filteredCats, formCategory])

  function resetFilters() {
    setQ('')
    setKind('')
    setCategoryId('')
    setDateFrom('')
    setDateTo('')
    setSortBy('date')
    setSortDir('desc')
    setOffset(0)
  }

  function resetForm() {
    setEditingId(null)
    setFormAmount('')
    setFormNote('')
    setNoteHint(null)
    setFormDate(todayISO())
    // Drop any manual Pay-from so the next expense uses this month's plan.
    // fundingTick refetches that plan; leaving the old id would log it again.
    payFromTouchedRef.current = false
    setPayFromId('')
    setFundingTick((n) => n + 1)
  }

  function startEdit(tx: Transaction) {
    const txKind = tx.category?.kind ?? 'expense'
    setEditingId(tx.id)
    setFormKind(txKind)
    setFormCategory(tx.category_id)
    setFormAmount(tx.amount)
    setFormDate(tx.date)
    setFormNote(tx.note ?? '')
    setNoteHint(null)
    setError(null)
    payFromTouchedRef.current = true
    setPayFromId(
      txKind === 'expense' && tx.covered_by_category_id ? tx.covered_by_category_id : '',
    )
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }

  function onNotePick(suggestion: NoteSuggestion) {
    setNoteHint(suggestion)
  }

  function applyHintCategory() {
    if (!noteHint) return
    setFormKind(noteHint.last_kind)
    setFormCategory(noteHint.last_category_id)
  }

  function cancelEdit() {
    resetForm()
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    if (!formCategory) {
      setError('Select a category')
      return
    }
    setSaving(true)
    setError(null)
    try {
      const creating = !editingId
      const payload: {
        category_id: string
        amount: string
        date: string
        note: string | null
        withdraw_from_category_id?: string | null
      } = {
        category_id: formCategory,
        amount: toMoneyString(formAmount),
        date: formDate,
        note: formNote.trim() || null,
      }
      if (formKind === 'expense' && payFromId) {
        payload.withdraw_from_category_id = payFromId
      } else if (formKind === 'expense' && editingId) {
        payload.withdraw_from_category_id = null
      }
      const promptKind = formKind
      const promptCat = categories.find((c) => c.id === formCategory)
      if (editingId) {
        await txApi.updateTransaction(editingId, payload)
      } else {
        await txApi.createTransaction(payload)
      }
      resetForm()
      setOffset(0)
      await load()
      if (creating && promptCat) {
        setRecurringPrompt({
          categoryId: promptCat.id,
          categoryName: promptCat.name,
          kind: promptKind,
          amount: payload.amount,
          date: payload.date,
          note: payload.note,
        })
      }
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.detail
          : editingId
            ? 'Could not update transaction'
            : 'Could not log transaction',
      )
    } finally {
      setSaving(false)
    }
  }

  async function onDelete(id: string) {
    try {
      await txApi.deleteTransaction(id)
      if (editingId === id) resetForm()
      await load()
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : 'Delete failed')
    }
  }

  function toggleSort(col: TransactionSortBy) {
    if (sortBy === col) {
      setSortDir((d) => (d === 'asc' ? 'desc' : 'asc'))
    } else {
      setSortBy(col)
      setSortDir(col === 'date' ? 'desc' : 'asc')
    }
    setOffset(0)
  }

  return (
    <div className="page">
      <header className="page-header">
        <div>
          <h1>Tracker</h1>
          <p className="muted">
            Log actual money movement. Search and filter to confirm what you
            already entered, or import a statement CSV into the review inbox.
          </p>
        </div>
      </header>

      <form className="panel stack" onSubmit={onSubmit}>
        <h3 className="section-title">
          {editingId ? 'Edit transaction' : 'Log transaction'}
        </h3>
        <div className="inline-form wrap">
          <label>
            Kind
            <select
              value={formKind}
              onChange={(e) => setFormKind(e.target.value as CategoryKind)}
            >
              <option value="income">Income</option>
              <option value="expense">Expense</option>
              <option value="savings">Savings</option>
            </select>
          </label>
          <label className="grow">
            Category
            <select
              value={formCategory}
              onChange={(e) => {
                payFromTouchedRef.current = false
                setFormCategory(e.target.value)
              }}
              required
            >
              {filteredCats.length === 0 ? (
                <option value="">No categories</option>
              ) : (
                filteredCats.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))
              )}
            </select>
          </label>
          <label>
            {formKind === 'savings' && selectedSavingsIsBucket
              ? 'Amount (+ in / − out)'
              : 'Amount'}
            <input
              inputMode="decimal"
              value={formAmount}
              onChange={(e) => setFormAmount(e.target.value)}
              required
              placeholder={
                formKind === 'savings' && selectedSavingsIsBucket
                  ? 'e.g. 200 or -150'
                  : '0.00'
              }
              aria-describedby={
                formKind === 'savings' ? 'savings-amount-hint' : undefined
              }
            />
          </label>
          <label>
            Date
            <input
              type="date"
              value={formDate}
              onChange={(e) => setFormDate(e.target.value)}
              required
            />
          </label>
          {formKind === 'expense' && savingsBuckets.length > 0 && (
            <label>
              Pay from
              <select
                value={payFromId}
                onChange={(e) => {
                  payFromTouchedRef.current = true
                  setPayFromId(e.target.value)
                }}
              >
                <option value="">This month’s income</option>
                {savingsBuckets.map((b) => (
                  <option key={b.id} value={b.id}>
                    {b.name}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label className="grow note-field">
            Note
            <NoteAutocomplete
              value={formNote}
              onChange={(v) => {
                setFormNote(v)
                setNoteHint(null)
              }}
              categoryId={formCategory || undefined}
              onPick={onNotePick}
            />
          </label>
          <button className="btn primary" type="submit" disabled={saving}>
            {saving
              ? 'Saving…'
              : editingId
                ? 'Save changes'
                : 'Add'}
          </button>
          {editingId && (
            <button
              className="btn ghost"
              type="button"
              onClick={cancelEdit}
              disabled={saving}
            >
              Cancel
            </button>
          )}
        </div>
        {noteHint && (
          <p className="note-memory-hint muted">
            Last logged {formatUsd(noteHint.last_amount)} under{' '}
            {noteHint.last_category_name} ({noteHint.last_date})
            {noteHint.last_category_id !== formCategory && (
              <>
                {' '}
                <button
                  type="button"
                  className="btn linkish"
                  onClick={applyHintCategory}
                >
                  Use that category
                </button>
              </>
            )}
          </p>
        )}
        {formKind === 'savings' && (
          <div id="savings-amount-hint">
            {selectedSavings && !isSavingsBucket(selectedSavings) ? (
              <p className="muted compact">
                Log what you paid toward {selectedSavings.name}. This counts as
                savings, not a spendable bucket.
              </p>
            ) : (
              <SavingsBucketsGuide variant="tracker" defaultOpen />
            )}
          </div>
        )}
      </form>

      {recurringPrompt && (
        <RecurringPrompt
          draft={recurringPrompt}
          onDismiss={() => setRecurringPrompt(null)}
          onCreated={() => setSchedulesKey((k) => k + 1)}
        />
      )}

      <CsvImportPanel
        categories={categories}
        onLedgerChange={() => {
          void load('silent')
        }}
      />

      <IncomeEstimatePanel />

      <RecurringSchedulesPanel
        categories={categories}
        reloadToken={schedulesKey}
        onLogged={() => {
          setOffset(0)
          void load()
        }}
      />

      <div className="panel stack">
        <h3 className="section-title">Find past entries</h3>
        <div className="inline-form wrap">
          <label className="grow">
            Search
            <input
              value={q}
              onChange={(e) => {
                setQ(e.target.value)
                setOffset(0)
              }}
              placeholder="Note, category, amount, date…"
            />
          </label>
          <label>
            Kind
            <select
              value={kind}
              onChange={(e) => {
                setKind(e.target.value as CategoryKind | '')
                setCategoryId('')
                setOffset(0)
              }}
            >
              <option value="">All</option>
              <option value="income">Income</option>
              <option value="expense">Expense</option>
              <option value="savings">Savings</option>
            </select>
          </label>
          <label>
            Category
            <select
              value={categoryId}
              onChange={(e) => {
                setCategoryId(e.target.value)
                setOffset(0)
              }}
            >
              <option value="">All</option>
              {filterCats.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </label>
          <label>
            From
            <input
              type="date"
              value={dateFrom}
              onChange={(e) => {
                setDateFrom(e.target.value)
                setOffset(0)
              }}
            />
          </label>
          <label>
            To
            <input
              type="date"
              value={dateTo}
              onChange={(e) => {
                setDateTo(e.target.value)
                setOffset(0)
              }}
            />
          </label>
          <button type="button" className="btn ghost" onClick={resetFilters}>
            Reset
          </button>
        </div>
      </div>

      {error && <p className="form-error">{error}</p>}

      {loading ? (
        <p className="muted">Loading…</p>
      ) : items.length === 0 ? (
        <p className="empty">
          No transactions match. Try clearing search or filters.
        </p>
      ) : (
        <VirtualizedTransactionList
          items={items}
          total={total}
          offset={offset}
          pageSize={PAGE_SIZE}
          sortBy={sortBy}
          sortDir={sortDir}
          editingId={editingId}
          onToggleSort={toggleSort}
          onEdit={startEdit}
          onDelete={(id) => void onDelete(id)}
          onPrev={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
          onNext={() => setOffset((o) => o + PAGE_SIZE)}
        />
      )}
    </div>
  )
}
