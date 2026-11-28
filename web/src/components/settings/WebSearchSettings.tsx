'use client'

import { useEffect, useState } from 'react'
import { toast } from 'sonner'
import { AlertCircle, Loader2, Plus, Save, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { api } from '@/lib/api/client'
import { errorDetail } from '@/lib/api/errors'
import type { components } from '@/lib/api/types'

type WebSearchSettingsResponse = components['schemas']['WebSearchSettingsResponse']
type Recency = WebSearchSettingsResponse['recency']

const RECENCY_OPTIONS: { value: Recency; label: string }[] = [
  { value: 'day', label: 'Past day' },
  { value: 'week', label: 'Past week' },
  { value: 'month', label: 'Past month' },
]

type CapKey = 'max_results_per_query' | 'max_results_per_run' | 'max_scrapes_per_run' | 'max_listings_per_run'

const CAPS: { key: CapKey; label: string; hint: string; min: number }[] = [
  { key: 'max_results_per_query', label: 'Results per query', hint: 'Search results requested per Search Query (max 100).', min: 1 },
  { key: 'max_results_per_run', label: 'ATS postings per run', hint: 'Cap on ATS postings fetched across all queries.', min: 1 },
  { key: 'max_scrapes_per_run', label: 'Page scrapes per run', hint: 'Cap on non-ATS pages scraped (Firecrawl credits). 0 turns scraping off.', min: 0 },
  { key: 'max_listings_per_run', label: 'Company boards per run', hint: 'Cap on company boards expanded from listing pages (no Firecrawl credits). 0 turns expansion off.', min: 0 },
]

/** Per-Search-Backend wording, keyed by the display name the API returns. */
const BACKEND_COPY: Record<string, { cost: string; resultsNote?: string }> = {
  SerpApi: { cost: 'searches', resultsNote: 'Every 10 results is one SerpApi search.' },
  Firecrawl: { cost: 'credits' },
}

/** Edits the profile's `providers.web_search` block in search_config.yaml. */
export function WebSearchSettings({ onSaved }: { onSaved?: () => void }) {
  const [settings, setSettings] = useState<WebSearchSettingsResponse | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    api.GET('/api/profile/{name}/web-search', { params: { path: { name: 'default' } } })
      .then(({ data, error }) => {
        if (data) setSettings(data)
        else setLoadError(errorDetail(error, 'Could not load Web Search settings'))
      })
      .catch(() => setLoadError('Could not reach the API'))
  }, [])

  if (loadError) return <p className="text-sm text-destructive">{loadError}</p>
  if (!settings) return <p className="text-sm text-muted-foreground">Loading…</p>

  const update = (patch: Partial<WebSearchSettingsResponse>) => setSettings({ ...settings, ...patch })
  const queries = settings.queries ?? []
  const setQuery = (index: number, value: string) =>
    update({ queries: queries.map((q, i) => (i === index ? value : q)) })
  // An empty cap would otherwise be sent as missing and silently reset to the server default.
  const backend = settings.search_backend
  const backendCopy = backend ? BACKEND_COPY[backend] : undefined
  const resultsHint = (hint: string) => (backendCopy?.resultsNote ? `${hint} ${backendCopy.resultsNote}` : hint)
  const capsValid = CAPS.every(({ key, min }) => Number.isInteger(settings[key]) && (settings[key] as number) >= min)

  const save = async () => {
    setSaving(true)
    try {
      const { data, error } = await api.PUT('/api/profile/{name}/web-search', {
        params: { path: { name: 'default' } },
        body: {
          enabled: settings.enabled,
          recency: settings.recency,
          max_results_per_query: settings.max_results_per_query,
          max_results_per_run: settings.max_results_per_run,
          max_scrapes_per_run: settings.max_scrapes_per_run,
          max_listings_per_run: settings.max_listings_per_run,
          queries,
        },
      })
      if (data) {
        setSettings(data)
        toast.success('Web Search settings saved.')
        onSaved?.()
      } else {
        toast.error(errorDetail(error, 'Could not save Web Search settings'))
      }
    } catch {
      toast.error('Could not reach the API')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="space-y-6 max-w-3xl">
      <p className="text-sm text-muted-foreground">
        {backend
          ? `Web Search runs your Search Queries through ${backend} and turns matching postings into jobs. Each run costs ${backend} ${backendCopy?.cost ?? 'credits'}.`
          : 'Web Search can’t pick a Search Backend: WEB_SEARCH_BACKEND has an unsupported value.'}{' '}
        The Search Backend is set in the deployment environment and can’t be changed here. These settings are saved to <code>providers.web_search</code> in{' '}
        <code>search_config.yaml</code>; saving rewrites that file, and any comments in it are lost.
      </p>

      {settings.unavailable_reason && (
        <div className="p-4 rounded-xl border border-amber-500/20 bg-amber-500/5 flex gap-3 text-xs text-muted-foreground">
          <AlertCircle className="h-4 w-4 text-amber-500 shrink-0" />
          <p>Web Search can&apos;t run yet: {settings.unavailable_reason} in your environment. You can still edit its settings.</p>
        </div>
      )}

      {settings.scraping_unavailable_reason && !settings.unavailable_reason && (
        <div className="p-4 rounded-xl border border-amber-500/20 bg-amber-500/5 flex gap-3 text-xs text-muted-foreground">
          <AlertCircle className="h-4 w-4 text-amber-500 shrink-0" />
          <p>
            Page scraping is off: {settings.scraping_unavailable_reason} in your environment. ATS postings and company
            boards still work, but pages such as LinkedIn results won&apos;t become jobs.
          </p>
        </div>
      )}

      <label className="flex items-start gap-3 rounded-2xl border border-border/40 bg-background/40 px-4 py-3">
        <Checkbox
          checked={settings.enabled ?? false}
          onCheckedChange={(checked) => update({ enabled: checked === true })}
          className="mt-0.5"
        />
        <div className="space-y-1">
          <div className="text-sm font-medium">Select Web Search by default</div>
          <p className="text-xs text-muted-foreground">
            When off, Web Search only runs if you pick it in the pipeline dialog or pass <code>--source web_search</code>.
          </p>
        </div>
      </label>

      <div className="space-y-3">
        <Label>Search Queries</Label>
        <p className="text-xs text-muted-foreground">
          Plain search strings. Restrict one to a site with <code>site:</code>, e.g.{' '}
          <code>site:jobs.ashbyhq.com &quot;senior python&quot; remote</code>.
        </p>
        {queries.length === 0 && <p className="text-sm text-muted-foreground italic">No Search Queries yet.</p>}
        {queries.map((query, index) => (
          <div key={index} className="flex items-center gap-2">
            <Input
              className="font-mono text-sm"
              value={query}
              placeholder='"staff engineer" fintech Berlin'
              aria-label={`Search Query ${index + 1}`}
              onChange={(e) => setQuery(index, e.target.value)}
            />
            <Button
              size="sm"
              variant="ghost"
              aria-label={`Remove Search Query ${index + 1}`}
              onClick={() => update({ queries: queries.filter((_, i) => i !== index) })}
            >
              <Trash2 className="h-4 w-4" />
            </Button>
          </div>
        ))}
        <Button size="sm" variant="outline" className="gap-2" onClick={() => update({ queries: [...queries, ''] })}>
          <Plus className="h-4 w-4" />
          Add Search Query
        </Button>
      </div>

      <div className="grid gap-4 sm:grid-cols-2">
        <div className="grid gap-2">
          <Label htmlFor="web-search-recency">Recency</Label>
          <Select value={settings.recency ?? 'week'} onValueChange={(value) => value && update({ recency: value as Recency })}>
            <SelectTrigger id="web-search-recency" className="w-full">
              <SelectValue>
                {RECENCY_OPTIONS.find((o) => o.value === settings.recency)?.label}
              </SelectValue>
            </SelectTrigger>
            <SelectContent>
              {RECENCY_OPTIONS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <p className="text-xs text-muted-foreground">Only search results from this period.</p>
        </div>
        {CAPS.map(({ key, label, hint, min }) => (
          <div key={key} className="grid gap-2">
            <Label htmlFor={`web-search-${key}`}>{label}</Label>
            <Input
              id={`web-search-${key}`}
              type="number"
              min={min}
              value={settings[key] ?? ''}
              onChange={(e) => update({ [key]: e.target.value === '' ? undefined : Number(e.target.value) })}
            />
            <p className="text-xs text-muted-foreground">{key === 'max_results_per_query' ? resultsHint(hint) : hint}</p>
          </div>
        ))}
      </div>

      <Button onClick={save} disabled={saving || !capsValid} className="gap-2">
        {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
        Save Web Search
      </Button>
    </div>
  )
}
