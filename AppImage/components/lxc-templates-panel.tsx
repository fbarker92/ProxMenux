"use client"

// VMs & LXCs > Templates: the container template archives of this node.
// Catalog and URL downloads run as Proxmox tasks and copies in their own
// unit on the node (flask_lxc_template_routes.py); this view starts them
// and follows them. An upload is streamed from the browser.

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import useSWR from "swr"
import {
  ArrowRightLeft, CheckCircle2, Copy, Download, ExternalLink, FileArchive, Loader2, MoreHorizontal, Pencil,
  RefreshCw, Search, ShieldAlert, ShieldCheck, ShieldQuestion, Trash2, Upload, X, XCircle,
} from "lucide-react"
import { fetchApi, getApiUrl, getAuthToken } from "../lib/api-config"
import { useT } from "../lib/i18n/provider"
import { cancelButtonClass, formatBytes } from "../lib/utils"
import { Badge } from "./ui/badge"
import { Button } from "./ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "./ui/dropdown-menu"
import { Input } from "./ui/input"
import { Progress } from "./ui/progress"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "./ui/select"
import { Switch } from "./ui/switch"

const API = "/api/lxc-templates/v1"
const DISMISSED = "proxmenux.lxcTemplates.dismissedJobs"
// The archive names the node accepts (scripts/lxc/plain_lxc_spec.py).
const ARCHIVE = /^[A-Za-z0-9][A-Za-z0-9_.+-]*\.(?:tar(?:\.(?:gz|xz|zst|bz2|lzma))?|tgz)$/
const ALGORITHMS = { md5: 32, sha1: 40, sha224: 56, sha256: 64, sha384: 96, sha512: 128 } as const
const NONE = "__none__"
const primary = "bg-blue-500 hover:bg-blue-600 text-white"
const filterButton = "inline-flex items-center justify-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition-colors"
const filterActive = "bg-blue-500 text-white shadow-sm"
const filterIdle = "text-muted-foreground hover:text-foreground hover:bg-background/60"

type Origin = "system" | "turnkey" | "custom" | "oci"
type Storage = { id: string; type: string; shared: boolean; available_bytes: number; total_bytes: number; unreadable?: boolean }
type Template = {
  volume_id: string; storage: string; name: string; size_bytes: number; ctime: number; format: string
  managed: boolean; origin: Origin
}
type CatalogEntry = {
  name: string; origin: "system" | "turnkey"; sha512: string; section?: string; os?: string; version?: string
  headline?: string; description?: string; infopage?: string; downloaded: string[]
}
type Job = {
  id: string; kind: "catalog" | "url" | "copy" | "move"; storage: string; filename: string; volume_id: string
  source: string; started: number; status: "running" | "succeeded" | "failed"; progress: number | null
  reason: string | null
}
type Inventory = {
  node: string; architecture: string; storages: Storage[]; templates: Template[]; catalog: CatalogEntry[]
  catalog_state: "available" | "empty" | "unavailable"; jobs: Job[]
}
type Verified = { volume_id: string; status: "verified" | "mismatch" | "no_reference"; sha512: string; expected?: string; origin?: string }
type Failure = Error & { body?: { error?: string; detail?: string | null } }
type Translate = ReturnType<typeof useT>

const originStyle: Record<Origin, string> = {
  system: "bg-blue-500/10 text-blue-500 border-blue-500/30",
  turnkey: "bg-amber-500/10 text-amber-500 border-amber-500/30",
  custom: "bg-violet-500/10 text-violet-400 border-violet-500/30",
  oci: "bg-cyan-500/10 text-cyan-500 border-cyan-500/30",
}

function post<T>(path: string, body: unknown): Promise<T> {
  return fetchApi<T>(`${API}/${path}`, { method: "POST", body: JSON.stringify(body) })
}

// The message of a refused or failed request, in the user's language.
function failureText(t: Translate, error: unknown): string {
  const body = (error as Failure | undefined)?.body
  const code = body?.error ?? (error instanceof Error ? error.message : "")
  const key = `lxcTemplates.errors.${code}`
  const text = t(key)
  const message = text === key ? t("lxcTemplates.errors.unavailable") : text
  return code === "pve_failed" && body?.detail ? `${message} ${body.detail}` : message
}

function suggestedName(url: string): string {
  try {
    const name = decodeURIComponent(new URL(url).pathname.split("/").pop() ?? "")
    return ARCHIVE.test(name) ? name : ""
  } catch {
    return ""
  }
}

function validName(name: string) {
  return name.length <= 180 && ARCHIVE.test(name)
}

function checksumValid(algorithm: string, checksum: string) {
  const length = ALGORITHMS[algorithm as keyof typeof ALGORITHMS]
  return algorithm === NONE || (length !== undefined && new RegExp(`^[0-9a-fA-F]{${length}}$`).test(checksum.trim()))
}

function Choice({ value, onChange, options, label, placeholder }: {
  value: string; onChange: (value: string) => void; options: { value: string; label?: string }[]
  label: string; placeholder?: string
}) {
  return <Select value={options.some(option => option.value === value) ? value : ""} onValueChange={onChange}>
    <SelectTrigger className="w-full min-w-0 [&>span]:truncate" aria-label={label}><SelectValue placeholder={placeholder} /></SelectTrigger>
    <SelectContent>
      {options.map(option => <SelectItem key={option.value} value={option.value}>{option.label ?? option.value}</SelectItem>)}
    </SelectContent>
  </Select>
}

function Field({ label, children, help }: { label: string; children: ReactNode; help?: string }) {
  return <label className="block space-y-1 text-sm">
    <span>{label}</span>{children}
    {help && <span className="block text-xs text-muted-foreground">{help}</span>}
  </label>
}

function Alert({ children }: { children: ReactNode }) {
  return <p role="alert" className="rounded-md border border-destructive/40 p-2 text-sm text-destructive [overflow-wrap:anywhere]">{children}</p>
}

function storageOptions(t: Translate, storages: Storage[]) {
  return storages.map(storage => ({
    value: storage.id,
    label: `${storage.id} · ${t("lxcTemplates.storageFree", { free: formatBytes(storage.available_bytes) })}`,
  }))
}

function ChecksumFields({ algorithm, checksum, onAlgorithm, onChecksum, t }: {
  algorithm: string; checksum: string; onAlgorithm: (value: string) => void; onChecksum: (value: string) => void; t: Translate
}) {
  return <div className="grid gap-3 sm:grid-cols-[10rem_1fr]">
    <Field label={t("lxcTemplates.url.checksumAlgorithm")}>
      <Choice value={algorithm} onChange={onAlgorithm} label={t("lxcTemplates.url.checksumAlgorithm")}
        options={[{ value: NONE, label: t("lxcTemplates.url.noChecksum") },
          ...Object.keys(ALGORITHMS).map(value => ({ value, label: value.toUpperCase() }))]} />
    </Field>
    {algorithm !== NONE && <Field label={t("lxcTemplates.url.checksum")}>
      <Input value={checksum} onChange={event => onChecksum(event.target.value)} className="font-mono text-xs"
        aria-invalid={Boolean(checksum) && !checksumValid(algorithm, checksum)} />
    </Field>}
  </div>
}

function OriginBadge({ origin, t }: { origin: Origin; t: Translate }) {
  return <Badge variant="outline" className={`shrink-0 ${originStyle[origin]}`}>{t(`lxcTemplates.origin.${origin}`)}</Badge>
}

// ── Download: from the catalog or a URL ────────────────────────────────

function DownloadDialog({ open, onOpenChange, inventory, onStarted, t }: {
  open: boolean; onOpenChange: (open: boolean) => void; inventory: Inventory; onStarted: () => void; t: Translate
}) {
  const [mode, setMode] = useState<"catalog" | "url">("catalog")
  const [query, setQuery] = useState("")
  const [template, setTemplate] = useState("")
  const [storage, setStorage] = useState(inventory.storages[0]?.id ?? "")
  const [url, setUrl] = useState("")
  const [filename, setFilename] = useState("")
  const [algorithm, setAlgorithm] = useState<string>(NONE)
  const [checksum, setChecksum] = useState("")
  const [verify, setVerify] = useState(true)
  const [busy, setBusy] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState("")

  useEffect(() => {
    if (open) {
      setError("")
      setStorage(current => inventory.storages.some(item => item.id === current) ? current : inventory.storages[0]?.id ?? "")
    }
  }, [open, inventory.storages])

  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  const entries = inventory.catalog.filter(entry => terms.every(term =>
    [entry.name, entry.headline, entry.os, entry.version, entry.origin].some(value => value?.toLowerCase().includes(term))))
  const selected = inventory.catalog.find(entry => entry.name === template)
  const ready = Boolean(storage) && (mode === "catalog"
    ? Boolean(selected) && !selected?.downloaded.includes(storage)
    : /^https?:\/\/\S+$/i.test(url.trim()) && validName(filename) && checksumValid(algorithm, checksum))

  async function refreshCatalog() {
    setRefreshing(true)
    setError("")
    try {
      await post("catalog/refresh", {})
      onStarted()
    } catch (failure) {
      setError(failureText(t, failure))
    } finally {
      setRefreshing(false)
    }
  }

  async function start() {
    setBusy(true)
    setError("")
    try {
      if (mode === "catalog") {
        await post("download/catalog", { storage, template })
      } else {
        await post("download/url", {
          storage, url: url.trim(), filename, verify_certificates: verify,
          ...(algorithm !== NONE && { checksum_algorithm: algorithm, checksum: checksum.trim() }),
        })
      }
      onStarted()
      onOpenChange(false)
      setTemplate("")
      setUrl("")
      setFilename("")
      setChecksum("")
      setAlgorithm(NONE)
    } catch (failure) {
      setError(failureText(t, failure))
    } finally {
      setBusy(false)
    }
  }

  return <Dialog open={open} onOpenChange={onOpenChange}>
    <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
      <DialogHeader>
        <DialogTitle className="flex items-center gap-2"><Download className="h-5 w-5 text-blue-500" />{t("lxcTemplates.downloadDialog.title")}</DialogTitle>
        <DialogDescription>{t("lxcTemplates.downloadDialog.description")}</DialogDescription>
      </DialogHeader>
      <div role="tablist" className="inline-flex w-full gap-1 rounded-lg border border-border bg-muted/40 p-1 sm:w-auto">
        {(["catalog", "url"] as const).map(key => <button key={key} type="button" role="tab" aria-selected={mode === key}
          onClick={() => { setMode(key); setError("") }}
          className={`${filterButton} flex-1 sm:flex-none ${mode === key ? filterActive : filterIdle}`}>
          {t(`lxcTemplates.${key}.tab`)}
        </button>)}
      </div>
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        {mode === "catalog" ? <>
          <div className="flex gap-2">
            <div className="relative min-w-0 flex-1">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
              <Input type="search" value={query} onChange={event => setQuery(event.target.value)} className="pl-8"
                placeholder={t("lxcTemplates.catalog.search")} aria-label={t("lxcTemplates.catalog.search")} />
            </div>
            <Button type="button" variant="outline" onClick={() => void refreshCatalog()} disabled={refreshing}>
              <RefreshCw className={`mr-1.5 h-4 w-4 ${refreshing ? "animate-spin" : ""}`} />
              {t(refreshing ? "lxcTemplates.catalog.refreshing" : "lxcTemplates.catalog.refresh")}
            </Button>
          </div>
          {inventory.catalog_state !== "available"
            ? <p className="text-sm text-muted-foreground">{t(`lxcTemplates.catalog.${inventory.catalog_state}`)}</p>
            : entries.length === 0
              ? <p className="text-sm text-muted-foreground">{t("lxcTemplates.catalog.noMatches")}</p>
              : <div role="listbox" aria-label={t("lxcTemplates.catalog.tab")}
                className="max-h-72 space-y-1 overflow-y-auto rounded-md border border-border p-1">
                {entries.map(entry => <button key={entry.name} type="button" role="option" aria-selected={entry.name === template}
                  onClick={() => setTemplate(entry.name)}
                  className={`block w-full rounded px-2 py-1.5 text-left text-sm ${entry.name === template ? "bg-blue-500/15 text-foreground" : "hover:bg-muted"}`}>
                  <span className="flex items-center justify-between gap-2">
                    <span className="min-w-0 font-medium [overflow-wrap:anywhere]">{entry.headline || entry.name}</span>
                    <OriginBadge origin={entry.origin} t={t} />
                  </span>
                  <span className="block text-xs text-muted-foreground [overflow-wrap:anywhere]">
                    {entry.name}
                    {entry.downloaded.length > 0 && ` · ${t("lxcTemplates.catalog.downloaded", { storages: entry.downloaded.join(", ") })}`}
                  </span>
                </button>)}
              </div>}
          {selected?.description && <p className="rounded-md bg-muted/40 p-2 text-xs text-muted-foreground [overflow-wrap:anywhere]">
            {selected.description}
            {selected.infopage && /^https?:\/\//.test(selected.infopage) && <a href={selected.infopage} target="_blank"
              rel="noreferrer noopener" className="ml-1 inline-flex items-center gap-0.5 text-blue-500 hover:underline">
              {t("lxcTemplates.catalog.info")}<ExternalLink className="h-3 w-3" />
            </a>}
          </p>}
        </> : <>
          <Field label={t("lxcTemplates.url.url")} help={t("lxcTemplates.url.urlHelp")}>
            <Input type="url" value={url} placeholder="https://" onChange={event => {
              const next = event.target.value
              if (!filename || filename === suggestedName(url)) setFilename(suggestedName(next))
              setUrl(next)
            }} />
          </Field>
          <Field label={t("lxcTemplates.url.filename")}>
            <Input value={filename} onChange={event => setFilename(event.target.value.trim())}
              aria-invalid={Boolean(filename) && !validName(filename)} />
          </Field>
          <ChecksumFields algorithm={algorithm} checksum={checksum} onAlgorithm={setAlgorithm} onChecksum={setChecksum} t={t} />
          <label className="flex items-center gap-3 text-sm">
            <Switch checked={verify} onCheckedChange={setVerify} />{t("lxcTemplates.url.verifyCertificates")}
          </label>
        </>}
        <Field label={t("lxcTemplates.storage")}>
          <Choice value={storage} onChange={setStorage} label={t("lxcTemplates.storage")} options={storageOptions(t, inventory.storages)} />
        </Field>
        {mode === "catalog" && selected?.downloaded.includes(storage) &&
          <p className="text-sm text-muted-foreground">{t("lxcTemplates.errors.template_exists")}</p>}
        {error && <Alert>{error}</Alert>}
      </fieldset>
      <DialogFooter className="gap-2">
        <Button type="button" variant="outline" className={cancelButtonClass} onClick={() => onOpenChange(false)}>{t("lxcTemplates.cancel")}</Button>
        <Button type="button" className={primary} disabled={!ready || busy} onClick={() => void start()}>
          {busy ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Download className="mr-1.5 h-4 w-4" />}
          {t("lxcTemplates.downloadDialog.start")}
        </Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
}

// ── Upload, streamed from the browser ──────────────────────────────────

function sendArchive(file: File, query: Record<string, string>, onProgress: (share: number) => void,
  signal: AbortSignal): Promise<{ volume_id: string }> {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest()
    request.open("POST", getApiUrl(`${API}/upload?${new URLSearchParams(query)}`))
    const token = getAuthToken()
    if (token) request.setRequestHeader("Authorization", `Bearer ${token}`)
    request.setRequestHeader("Content-Type", "application/octet-stream")
    request.upload.onprogress = event => { if (event.lengthComputable) onProgress(Math.floor(event.loaded * 100 / event.total)) }
    request.onload = () => {
      let body: { error?: string; detail?: string | null; volume_id?: string } | undefined
      try { body = JSON.parse(request.responseText) } catch { body = undefined }
      if (request.status >= 200 && request.status < 300 && body?.volume_id) resolve({ volume_id: body.volume_id })
      else reject(Object.assign(new Error(body?.error ?? "unavailable"), { body: body ?? { error: "unavailable" } }))
    }
    request.onerror = () => reject(Object.assign(new Error("network"), { body: { error: "network" } }))
    request.onabort = () => reject(Object.assign(new Error("aborted"), { body: { error: "aborted" } }))
    signal.addEventListener("abort", () => request.abort())
    request.send(file)
  })
}

function UploadDialog({ open, onOpenChange, inventory, onUploaded, t }: {
  open: boolean; onOpenChange: (open: boolean) => void; inventory: Inventory; onUploaded: () => void; t: Translate
}) {
  const [file, setFile] = useState<File | null>(null)
  const [filename, setFilename] = useState("")
  const [storage, setStorage] = useState(inventory.storages[0]?.id ?? "")
  const [algorithm, setAlgorithm] = useState<string>(NONE)
  const [checksum, setChecksum] = useState("")
  const [progress, setProgress] = useState<number | null>(null)
  const [error, setError] = useState("")
  const [done, setDone] = useState("")
  const controller = useRef<AbortController | null>(null)

  useEffect(() => {
    if (open) {
      setError("")
      setDone("")
      setStorage(current => inventory.storages.some(item => item.id === current) ? current : inventory.storages[0]?.id ?? "")
    }
  }, [open, inventory.storages])

  const busy = progress !== null
  const target = inventory.storages.find(item => item.id === storage)
  const tooBig = Boolean(file && target && file.size > target.available_bytes)
  const ready = Boolean(file && file.size > 0 && target) && validName(filename) && checksumValid(algorithm, checksum) && !tooBig

  async function start() {
    if (!file) return
    controller.current = new AbortController()
    setError("")
    setDone("")
    setProgress(0)
    try {
      await sendArchive(file, {
        storage, filename,
        ...(algorithm !== NONE && { checksum_algorithm: algorithm, checksum: checksum.trim() }),
      }, setProgress, controller.current.signal)
      setDone(t("lxcTemplates.uploadDialog.done", { name: filename, storage }))
      setFile(null)
      setFilename("")
      setChecksum("")
      onUploaded()
    } catch (failure) {
      if ((failure as Failure).body?.error !== "aborted") setError(failureText(t, failure))
    } finally {
      setProgress(null)
      controller.current = null
    }
  }

  function changeOpen(next: boolean) {
    if (!next) controller.current?.abort()
    onOpenChange(next)
  }

  return <Dialog open={open} onOpenChange={changeOpen}>
    <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-lg">
      <DialogHeader>
        <DialogTitle className="flex items-center gap-2"><Upload className="h-5 w-5 text-blue-500" />{t("lxcTemplates.uploadDialog.title")}</DialogTitle>
        <DialogDescription>{t("lxcTemplates.uploadDialog.description", { node: inventory.node })}</DialogDescription>
      </DialogHeader>
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        <Field label={t("lxcTemplates.uploadDialog.file")}>
          <Input type="file" accept=".tar,.tgz,.gz,.xz,.zst,.bz2,.lzma" onChange={event => {
            const chosen = event.target.files?.[0] ?? null
            setFile(chosen)
            setDone("")
            if (chosen) setFilename(chosen.name)
          }} />
        </Field>
        <Field label={t("lxcTemplates.uploadDialog.filename")}>
          <Input value={filename} onChange={event => setFilename(event.target.value.trim())}
            aria-invalid={Boolean(filename) && !validName(filename)} />
        </Field>
        <Field label={t("lxcTemplates.storage")}>
          <Choice value={storage} onChange={setStorage} label={t("lxcTemplates.storage")} options={storageOptions(t, inventory.storages)} />
        </Field>
        <ChecksumFields algorithm={algorithm} checksum={checksum} onAlgorithm={setAlgorithm} onChecksum={setChecksum} t={t} />
      </fieldset>
      {file && <p className="text-xs text-muted-foreground">{formatBytes(file.size)}</p>}
      {filename && !validName(filename) && <p className="text-xs text-muted-foreground">{t("lxcTemplates.nameHelp")}</p>}
      {tooBig && <Alert>{t("lxcTemplates.errors.disk_space_insufficient")}</Alert>}
      {busy && <div className="space-y-1" role="status">
        <Progress value={progress ?? 0} />
        <p className="text-xs text-muted-foreground">{progress !== null && progress >= 100
          ? t("lxcTemplates.uploadDialog.verifying") : t("lxcTemplates.uploadDialog.uploading", { percent: progress ?? 0 })}</p>
      </div>}
      {error && <Alert>{error}</Alert>}
      {done && <p role="status" className="flex items-center gap-2 text-sm text-green-500"><CheckCircle2 className="h-4 w-4" />{done}</p>}
      <DialogFooter className="gap-2">
        <Button type="button" variant="outline" className={cancelButtonClass}
          onClick={() => busy ? controller.current?.abort() : changeOpen(false)}>
          {t(busy ? "lxcTemplates.cancel" : "lxcTemplates.close")}
        </Button>
        <Button type="button" className={primary} disabled={!ready || busy} onClick={() => void start()}>
          {busy ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Upload className="mr-1.5 h-4 w-4" />}
          {t("lxcTemplates.uploadDialog.start")}
        </Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
}

// ── One archive: rename, copy/move, delete, verify ──────────────────────

type Action = { kind: "rename" | "copy" | "move" | "delete" | "verify"; template: Template }

function ActionDialog({ action, onClose, inventory, onChanged, t }: {
  action: Action | null; onClose: () => void; inventory: Inventory; onChanged: () => void; t: Translate
}) {
  const [filename, setFilename] = useState("")
  const [storage, setStorage] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [verified, setVerified] = useState<Verified | null>(null)

  useEffect(() => {
    if (!action) return
    setError("")
    setVerified(null)
    setBusy(false)
    setFilename(action.template.name)
    setStorage(inventory.storages.find(item => item.id !== action.template.storage)?.id ?? "")
    if (action.kind !== "verify") return
    let current = true
    setBusy(true)
    post<Verified>("verify", { volume_id: action.template.volume_id })
      .then(result => { if (current) setVerified(result) })
      .catch(failure => { if (current) setError(failureText(t, failure)) })
      .finally(() => { if (current) setBusy(false) })
    return () => { current = false }
    // Only a new action starts this; the list refreshing under it does not.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [action])

  if (!action) return null
  const { kind, template } = action
  const targets = inventory.storages.filter(item => item.id !== template.storage)

  async function confirm() {
    setBusy(true)
    setError("")
    try {
      if (kind === "rename") await post("rename", { volume_id: template.volume_id, filename })
      else if (kind === "delete") await post("delete", { volume_id: template.volume_id })
      else await post("copy", { volume_id: template.volume_id, storage, move: kind === "move" })
      onChanged()
      onClose()
    } catch (failure) {
      setError(failureText(t, failure))
    } finally {
      setBusy(false)
    }
  }

  const title = kind === "rename" ? t("lxcTemplates.renameDialog.title")
    : kind === "delete" ? t("lxcTemplates.deleteDialog.title")
      : kind === "verify" ? t("lxcTemplates.verifyDialog.title")
        : t(kind === "move" ? "lxcTemplates.copyDialog.titleMove" : "lxcTemplates.copyDialog.titleCopy")
  const ready = kind === "rename" ? validName(filename) && filename !== template.name
    : kind === "copy" || kind === "move" ? Boolean(storage) && targets.length > 0 : true
  const VerifyIcon = verified?.status === "verified" ? ShieldCheck : verified?.status === "mismatch" ? ShieldAlert : ShieldQuestion

  return <Dialog open onOpenChange={open => { if (!open && (!busy || kind === "verify")) onClose() }}>
    <DialogContent className="sm:max-w-lg">
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        <DialogDescription className="[overflow-wrap:anywhere]">
          {kind === "rename" ? t("lxcTemplates.renameDialog.description", { storage: template.storage })
            : kind === "delete" ? t("lxcTemplates.deleteDialog.description", { name: template.name, storage: template.storage })
              : t("lxcTemplates.copyDialog.description", { name: template.name, source: template.storage })}
        </DialogDescription>
      </DialogHeader>
      {kind === "rename" && <fieldset disabled={busy} className="min-w-0 space-y-2">
        <Field label={t("lxcTemplates.renameDialog.filename")} help={t("lxcTemplates.nameHelp")}>
          <Input value={filename} onChange={event => setFilename(event.target.value.trim())} aria-invalid={!validName(filename)} />
        </Field>
        {(template.origin === "system" || template.origin === "turnkey") &&
          <p className="text-xs text-muted-foreground">{t("lxcTemplates.renameDialog.catalogNote")}</p>}
      </fieldset>}
      {(kind === "copy" || kind === "move") && (targets.length
        ? <Field label={t("lxcTemplates.copyDialog.target")}>
          <Choice value={storage} onChange={setStorage} label={t("lxcTemplates.copyDialog.target")} options={storageOptions(t, targets)} />
        </Field>
        : <p className="text-sm text-muted-foreground">{t("lxcTemplates.copyDialog.noTarget")}</p>)}
      {kind === "verify" && (busy
        ? <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />{t("lxcTemplates.verifyDialog.running")}</p>
        : verified && <div className="space-y-2 text-sm">
          <p role="status" className={`flex items-start gap-2 ${verified.status === "verified" ? "text-green-500" : verified.status === "mismatch" ? "text-destructive" : "text-muted-foreground"}`}>
            <VerifyIcon className="mt-0.5 h-4 w-4 shrink-0" />
            {t(`lxcTemplates.verifyDialog.${verified.status}`, { origin: t(`lxcTemplates.origin.${verified.origin ?? "system"}`) })}
          </p>
          <div>
            <span className="text-xs text-muted-foreground">{t("lxcTemplates.verifyDialog.actual")}</span>
            <code className="block break-all rounded bg-muted/50 p-2 text-xs">{verified.sha512}</code>
          </div>
          {verified.expected && verified.status === "mismatch" && <div>
            <span className="text-xs text-muted-foreground">{t("lxcTemplates.verifyDialog.expected")}</span>
            <code className="block break-all rounded bg-muted/50 p-2 text-xs">{verified.expected}</code>
          </div>}
        </div>)}
      {error && <Alert>{error}</Alert>}
      <DialogFooter className="gap-2">
        <Button type="button" variant="outline" className={cancelButtonClass} disabled={busy && kind !== "verify"} onClick={onClose}>
          {t(kind === "verify" ? "lxcTemplates.close" : "lxcTemplates.cancel")}
        </Button>
        {kind !== "verify" && <Button type="button" disabled={!ready || busy} onClick={() => void confirm()}
          className={kind === "delete" ? "bg-red-600 hover:bg-red-700 text-white" : primary}>
          {busy && <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />}
          {kind === "rename" ? t("lxcTemplates.renameDialog.confirm") : kind === "delete" ? t("lxcTemplates.deleteDialog.confirm")
            : t(kind === "move" ? "lxcTemplates.copyDialog.confirmMove" : "lxcTemplates.copyDialog.confirmCopy")}
        </Button>}
      </DialogFooter>
    </DialogContent>
  </Dialog>
}

// ── Transfers ──────────────────────────────────────────────────────────

function JobList({ jobs, onDismiss, t }: { jobs: Job[]; onDismiss: (id: string) => void; t: Translate }) {
  if (!jobs.length) return null
  return <section aria-label={t("lxcTemplates.jobs.title")} className="space-y-2">
    <h3 className="text-sm font-medium text-muted-foreground">{t("lxcTemplates.jobs.title")}</h3>
    {jobs.map(job => <div key={job.id} className="rounded-md border border-border bg-muted/20 px-3 py-2">
      <div className="flex items-center gap-2 text-sm">
        {job.status === "running" ? <Loader2 className="h-4 w-4 shrink-0 animate-spin text-blue-500" />
          : job.status === "succeeded" ? <CheckCircle2 className="h-4 w-4 shrink-0 text-green-500" />
            : <XCircle className="h-4 w-4 shrink-0 text-destructive" />}
        <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
          <span className="text-muted-foreground">{t(`lxcTemplates.jobs.kind.${job.kind}`)} </span>
          <span className="font-medium">{job.filename}</span>
          <span className="text-muted-foreground"> {t("lxcTemplates.jobs.to", { storage: job.storage })}</span>
        </span>
        <span className="shrink-0 text-xs text-muted-foreground">
          {job.status === "running" && job.progress !== null ? `${job.progress}%` : t(`lxcTemplates.jobs.${job.status}`)}
        </span>
        {job.status !== "running" && <button type="button" onClick={() => onDismiss(job.id)} aria-label={t("lxcTemplates.jobs.dismiss")}
          className="inline-flex h-6 w-6 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground">
          <X className="h-4 w-4" />
        </button>}
      </div>
      {job.status === "running" && <Progress value={job.progress ?? 0}
        className={`mt-2 h-1.5 ${job.progress === null ? "animate-pulse" : ""}`} />}
      {job.status === "failed" && job.reason && <p className="mt-1 text-xs text-destructive [overflow-wrap:anywhere]">
        {job.reason === "interrupted" ? t("lxcTemplates.jobs.interrupted") : job.reason}
      </p>}
    </div>)}
  </section>
}

// ── The panel ──────────────────────────────────────────────────────────

function savedDismissals(): string[] {
  try {
    const saved = JSON.parse(window.localStorage.getItem(DISMISSED) ?? "[]")
    return Array.isArray(saved) ? saved.filter((id): id is string => typeof id === "string").slice(-50) : []
  } catch {
    return []
  }
}

export function LxcTemplatesPanel({ onTemplatesChanged }: { onTemplatesChanged?: () => void }) {
  const t = useT()
  const { data, error, isLoading, mutate } = useSWR<Inventory>(`${API}/`, (path: string) => fetchApi<Inventory>(path),
    { revalidateOnFocus: false })
  const [jobs, setJobs] = useState<Job[]>([])
  const [query, setQuery] = useState("")
  const [storageFilter, setStorageFilter] = useState("all")
  const [originFilter, setOriginFilter] = useState<"all" | Origin>("all")
  const [downloadOpen, setDownloadOpen] = useState(false)
  const [uploadOpen, setUploadOpen] = useState(false)
  const [action, setAction] = useState<Action | null>(null)
  const [dismissed, setDismissed] = useState<string[]>(savedDismissals)
  const running = jobs.some(job => job.status === "running")
  const statuses = useRef(new Map<string, Job["status"]>())

  useEffect(() => { if (data) setJobs(data.jobs) }, [data])

  // Follow the transfers while any runs; a finished one changes the list.
  useEffect(() => {
    if (!running) return
    const timer = setInterval(() => {
      fetchApi<{ jobs: Job[] }>(`${API}/jobs`).then(result => setJobs(result.jobs)).catch(() => undefined)
    }, 2000)
    return () => clearInterval(timer)
  }, [running])
  useEffect(() => {
    let finished = false
    for (const job of jobs) {
      if (statuses.current.get(job.id) === "running" && job.status !== "running") finished = true
      statuses.current.set(job.id, job.status)
    }
    if (finished) {
      void mutate()
      onTemplatesChanged?.()
    }
  }, [jobs, mutate, onTemplatesChanged])

  function dismiss(id: string) {
    setDismissed(current => {
      const next = [...current, id].slice(-50)
      try { window.localStorage.setItem(DISMISSED, JSON.stringify(next)) } catch { /* kept for this view only */ }
      return next
    })
  }

  function changed() {
    void mutate()
    onTemplatesChanged?.()
  }

  const templates = useMemo(() => {
    const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
    return (data?.templates ?? []).filter(item =>
      (storageFilter === "all" || item.storage === storageFilter)
      && (originFilter === "all" || item.origin === originFilter)
      && terms.every(term => item.name.toLowerCase().includes(term)))
  }, [data, query, storageFilter, originFilter])
  const counts = useMemo(() => {
    const result: Record<"all" | Origin, number> = { all: 0, system: 0, turnkey: 0, custom: 0, oci: 0 }
    for (const item of data?.templates ?? []) {
      result.all++
      result[item.origin]++
    }
    return result
  }, [data])
  const shownJobs = jobs.filter(job => job.status === "running" || !dismissed.includes(job.id))

  if (isLoading && !data) {
    return <p role="status" className="flex items-center justify-center gap-2 py-8 text-sm text-muted-foreground">
      <Loader2 className="h-4 w-4 animate-spin" />{t("lxcTemplates.loading")}
    </p>
  }
  if (!data) {
    return <div className="space-y-3 py-6 text-center">
      <Alert>{error ? failureText(t, error) : t("lxcTemplates.loadError")}</Alert>
      <Button type="button" variant="outline" onClick={() => void mutate()}>{t("lxcTemplates.retry")}</Button>
    </div>
  }

  const noStorage = data.storages.length === 0
  const date = (ctime: number) => ctime > 0 ? new Date(ctime * 1000).toLocaleDateString() : "—"
  return <div className="space-y-4">
    <div className="flex flex-wrap items-center gap-2">
      <div className="relative min-w-0 flex-[1_1_12rem]">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
        <input type="text" inputMode="search" value={query} onChange={event => setQuery(event.target.value)}
          placeholder={t("lxcTemplates.searchPlaceholder")} aria-label={t("lxcTemplates.searchAriaLabel")}
          className="h-9 w-full rounded-md border border-border bg-card py-2 pl-8 pr-8 text-sm text-foreground placeholder:text-muted-foreground focus:border-border/80 focus:outline-none focus:ring-1 focus:ring-ring" />
        {query && <button type="button" onClick={() => setQuery("")} aria-label={t("vmLxc.filters.clearSearch")}
          className="absolute right-1.5 top-1/2 inline-flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground">
          <X className="h-4 w-4" />
        </button>}
      </div>
      {data.storages.length > 1 && <div className="w-full sm:w-48">
        <Choice value={storageFilter} onChange={setStorageFilter} label={t("lxcTemplates.storageFilter")}
          options={[{ value: "all", label: t("lxcTemplates.allStorages") }, ...data.storages.map(item => ({ value: item.id }))]} />
      </div>}
      <div role="group" aria-label={t("lxcTemplates.originFilter")}
        className="flex w-full flex-wrap gap-1 rounded-lg border border-border bg-muted/40 p-1 md:w-auto">
        {(["all", "system", "turnkey", "custom", "oci"] as const).filter(key => key === "all" || counts[key] > 0).map(key =>
          <button key={key} type="button" aria-pressed={originFilter === key} onClick={() => setOriginFilter(key)}
            className={`${filterButton} ${originFilter === key ? filterActive : filterIdle}`}>
            {t(`lxcTemplates.origin.${key}`)}
            <span className={`text-xs tabular-nums ${originFilter === key ? "text-white/80" : "opacity-70"}`}>{counts[key]}</span>
          </button>)}
      </div>
      <div className="ml-auto flex gap-2">
        <Button type="button" variant="outline" size="icon" onClick={() => void mutate()}
          aria-label={t("lxcTemplates.refresh")} title={t("lxcTemplates.refresh")}>
          <RefreshCw className="h-4 w-4" />
        </Button>
        <Button type="button" variant="outline" disabled={noStorage} onClick={() => setUploadOpen(true)}>
          <Upload className="mr-1.5 h-4 w-4" />{t("lxcTemplates.upload")}
        </Button>
        <Button type="button" className={primary} disabled={noStorage} onClick={() => setDownloadOpen(true)}>
          <Download className="mr-1.5 h-4 w-4" />{t("lxcTemplates.download")}
        </Button>
      </div>
    </div>

    {noStorage && <p className="rounded-md border border-border bg-muted/30 p-3 text-sm text-muted-foreground">{t("lxcTemplates.noStorage")}</p>}
    <JobList jobs={shownJobs} onDismiss={dismiss} t={t} />

    {data.templates.length === 0
      ? !noStorage && <p className="py-8 text-center text-sm text-muted-foreground">{t("lxcTemplates.empty")}</p>
      : templates.length === 0
        ? <p className="py-8 text-center text-sm text-muted-foreground">{t("lxcTemplates.noMatches")}</p>
        : <div role="table" aria-label={t("lxcTemplates.tabs.templates")} className="space-y-1.5">
          <div role="row" className="hidden grid-cols-[minmax(0,1fr)_8rem_6rem_7rem_2.5rem] gap-3 px-3 text-xs text-muted-foreground md:grid">
            <span role="columnheader">{t("lxcTemplates.columns.name")}</span>
            <span role="columnheader">{t("lxcTemplates.columns.storage")}</span>
            <span role="columnheader" className="text-right">{t("lxcTemplates.columns.size")}</span>
            <span role="columnheader">{t("lxcTemplates.columns.added")}</span>
            <span role="columnheader" className="sr-only">{t("lxcTemplates.columns.actions")}</span>
          </div>
          {templates.map(item => <div role="row" key={item.volume_id}
            className="grid grid-cols-[minmax(0,1fr)_2.5rem] items-center gap-x-3 gap-y-1 rounded-md bg-muted/30 px-3 py-2 md:grid-cols-[minmax(0,1fr)_8rem_6rem_7rem_2.5rem]">
            <span role="cell" className="flex min-w-0 flex-wrap items-center gap-2">
              <FileArchive className="h-4 w-4 shrink-0 text-muted-foreground" />
              <span className="min-w-0 text-sm font-medium [overflow-wrap:anywhere]">{item.name}</span>
              <OriginBadge origin={item.origin} t={t} />
            </span>
            <span role="cell" className="col-start-1 text-xs text-muted-foreground md:col-start-auto md:text-sm">
              <span className="md:hidden">{item.storage} · {formatBytes(item.size_bytes)} · {date(item.ctime)}</span>
              <span className="hidden md:inline">{item.storage}</span>
            </span>
            <span role="cell" className="hidden text-right text-sm tabular-nums md:block">{formatBytes(item.size_bytes)}</span>
            <span role="cell" className="hidden text-sm text-muted-foreground md:block">{date(item.ctime)}</span>
            <span role="cell" className="col-start-2 row-span-2 row-start-1 justify-self-end md:col-start-auto md:row-span-1 md:row-start-auto">
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button type="button" variant="ghost" size="icon" className="h-8 w-8" disabled={!item.managed}
                    aria-label={t("lxcTemplates.actions.menu", { name: item.name })}>
                    <MoreHorizontal className="h-4 w-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuItem onSelect={() => setAction({ kind: "verify", template: item })}>
                    <ShieldCheck className="mr-2 h-4 w-4" />{t("lxcTemplates.actions.verify")}
                  </DropdownMenuItem>
                  <DropdownMenuItem onSelect={() => setAction({ kind: "rename", template: item })}>
                    <Pencil className="mr-2 h-4 w-4" />{t("lxcTemplates.actions.rename")}
                  </DropdownMenuItem>
                  <DropdownMenuItem disabled={data.storages.length < 2} onSelect={() => setAction({ kind: "copy", template: item })}>
                    <Copy className="mr-2 h-4 w-4" />{t("lxcTemplates.actions.copy")}
                  </DropdownMenuItem>
                  <DropdownMenuItem disabled={data.storages.length < 2} onSelect={() => setAction({ kind: "move", template: item })}>
                    <ArrowRightLeft className="mr-2 h-4 w-4" />{t("lxcTemplates.actions.move")}
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem className="text-red-500 focus:text-red-500" onSelect={() => setAction({ kind: "delete", template: item })}>
                    <Trash2 className="mr-2 h-4 w-4" />{t("lxcTemplates.actions.delete")}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </span>
          </div>)}
        </div>}

    <DownloadDialog open={downloadOpen} onOpenChange={setDownloadOpen} inventory={data} t={t} onStarted={() => void mutate()} />
    <UploadDialog open={uploadOpen} onOpenChange={setUploadOpen} inventory={data} t={t} onUploaded={changed} />
    <ActionDialog action={action} onClose={() => setAction(null)} inventory={data} onChanged={changed} t={t} />
  </div>
}
