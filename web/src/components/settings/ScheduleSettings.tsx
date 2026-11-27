'use client'

import { useEffect, useState } from 'react'
import { toast } from 'sonner'
import { Loader2, Save } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { api } from '@/lib/api/client'
import type { components } from '@/lib/api/types'

type ScheduleResponse = components['schemas']['ScheduleResponse']
type Weekday = ScheduleResponse['weekday']
type LastRun = NonNullable<ScheduleResponse['last_run']>

const WEEKDAYS: { value: Weekday; label: string }[] = [
  { value: 'monday', label: 'Monday' },
  { value: 'tuesday', label: 'Tuesday' },
  { value: 'wednesday', label: 'Wednesday' },
  { value: 'thursday', label: 'Thursday' },
  { value: 'friday', label: 'Friday' },
  { value: 'saturday', label: 'Saturday' },
  { value: 'sunday', label: 'Sunday' },
]

function errorDetail(error: unknown, fallback: string): string {
  const detail = (error as { detail?: unknown } | undefined)?.detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg)
  return fallback
}

function formatDue(iso: string, timezone: string | null | undefined): string {
  const options: Intl.DateTimeFormatOptions = {
    weekday: 'long',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }
  try {
    return new Date(iso).toLocaleString('en-GB', { ...options, ...(timezone ? { timeZone: timezone } : {}) })
  } catch {
    return iso
  }
}

function formatWhen(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('en-GB', { weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

function countLabel(count: number | null | undefined, noun: string): string | null {
  return typeof count === 'number' ? `${count} ${noun}` : null
}

/** Shows how the last Scheduled Run ended: its time, then counts, the error, or that it was stopped. */
function LastRunSummary({ run }: { run: LastRun | null | undefined }) {
  if (!run) {
    return (
      <div>
        <span className="text-muted-foreground">Last run: </span>none yet
      </div>
    )
  }
  const when = formatWhen(run.finished_at)
  const counts = [countLabel(run.new_jobs, 'new postings'), countLabel(run.scored, 'scored')].filter(Boolean)
  return (
    <div>
      <span className="text-muted-foreground">Last run: </span>
      {run.status === 'done' && (
        <span>
          {when}, finished{counts.length ? `: ${counts.join(', ')}` : ''}
        </span>
      )}
      {run.status === 'error' && (
        <span className="text-destructive">
          {when}, failed{run.error ? `: ${run.error}` : ''}
        </span>
      )}
      {run.status === 'cancelled' && <span>{when}, stopped</span>}
    </div>
  )
}

/** Edits the profile's weekly Schedule: the day and time a Scheduled Run starts. */
export function ScheduleSettings() {
  const [settings, setSettings] = useState<ScheduleResponse | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    api.GET('/api/profile/{name}/schedule', { params: { path: { name: 'default' } } })
      .then(({ data, error }) => {
        if (data) setSettings(data)
        else setLoadError(errorDetail(error, 'Could not load the weekly run settings'))
      })
      .catch(() => setLoadError('Could not reach the API'))
  }, [])

  if (loadError) return <p className="text-sm text-destructive">{loadError}</p>
  if (!settings) return <p className="text-sm text-muted-foreground">Loading…</p>

  const update = (patch: Partial<ScheduleResponse>) => setSettings({ ...settings, ...patch })
  const timeValid = /^([01]\d|2[0-3]):[0-5]\d$/.test(settings.time)

  const save = async () => {
    setSaving(true)
    try {
      const { data, error } = await api.PUT('/api/profile/{name}/schedule', {
        params: { path: { name: 'default' } },
        body: {
          enabled: settings.enabled,
          weekday: settings.weekday,
          time: settings.time,
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        },
      })
      if (data) {
        setSettings(data)
        toast.success('Weekly run saved.')
      } else {
        toast.error(errorDetail(error, 'Could not save the weekly run'))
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
        A weekly run collects, pre-filters and scores new postings with your default Job Providers, exactly as pressing
        Run does. It only happens while the Job Radar API server is running; if it was off at the time, the run starts
        once the server is back. Saved in the profile&apos;s database, not in <code>search_config.yaml</code>.
      </p>

      <label className="flex items-start gap-3 rounded-2xl border border-border/40 bg-background/40 px-4 py-3">
        <Checkbox
          checked={settings.enabled}
          onCheckedChange={(checked) => update({ enabled: checked === true })}
          className="mt-0.5"
        />
        <div className="space-y-1">
          <div className="text-sm font-medium">Run weekly</div>
          <p className="text-xs text-muted-foreground">
            Turning this on doesn&apos;t start a run right away; the first one happens at the next chosen day and time.
          </p>
        </div>
      </label>

      <div className="grid gap-4 sm:grid-cols-2">
        <div className="space-y-2">
          <Label>Weekday</Label>
          <Select value={settings.weekday} onValueChange={(value) => value && update({ weekday: value as Weekday })}>
            <SelectTrigger>
              <SelectValue>{WEEKDAYS.find((d) => d.value === settings.weekday)?.label}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {WEEKDAYS.map((day) => (
                <SelectItem key={day.value} value={day.value}>
                  {day.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="space-y-2">
          <Label htmlFor="schedule-time">Time</Label>
          <Input
            id="schedule-time"
            type="time"
            value={settings.time}
            onChange={(e) => update({ time: e.target.value })}
          />
        </div>
      </div>

      <div className="space-y-1 text-sm">
        <div>
          <span className="text-muted-foreground">Timezone: </span>
          {settings.timezone ?? 'not saved yet'}
        </div>
        <p className="text-xs text-muted-foreground">
          Saving stores this browser&apos;s timezone ({Intl.DateTimeFormat().resolvedOptions().timeZone}).
        </p>
        <div>
          <span className="text-muted-foreground">Next run: </span>
          {settings.enabled && settings.next_run_at
            ? formatDue(settings.next_run_at, settings.timezone)
            : 'not scheduled'}
        </div>
        <LastRunSummary run={settings.last_run} />
      </div>

      <Button onClick={save} disabled={saving || !timeValid} className="gap-2">
        {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
        Save weekly run
      </Button>
    </div>
  )
}
