"use client"

// The whole cluster at once, next to the per-node tabs: quorum and HA, a
// card per node, and every guest of every node with its power, migration
// and HA. Power control goes through /api/vms/<vmid>/control, which already
// runs on the node of the guest; the rest through /api/cluster/*. A node's
// own Monitor opens from its card for everything else about that node.

import { useEffect, useMemo, useRef, useState } from "react"
import useSWR from "swr"
import {
  AlertTriangle, ArrowRightLeft, Boxes, CheckCircle2, Cpu, ExternalLink, Layers, Loader2, Lock,
  MoreHorizontal, Play, Power, RotateCw, Search, Server, ShieldCheck, ShieldOff, Square, Wrench, X,
} from "lucide-react"
import { fetchApi } from "../lib/api-config"
import { useT } from "../lib/i18n/provider"
import { useAccess } from "../lib/access"
import { cancelButtonClass, formatBytes } from "../lib/utils"
import { getStorageUsageColor } from "../lib/storage-usage-color"
import { tagToColor } from "../lib/pve-tag-color"
import { waitForVmControlTask } from "../lib/vm-control"
import {
  TaskFailed, percent, waitForClusterTask,
  type ClusterGuest, type ClusterNode, type ClusterOverview, type MigrationAccepted,
} from "../lib/cluster"
import { linkHref, type MonitorLinks } from "./monitor-switcher"
import { ClusterMigrateDialog } from "./cluster-migrate-dialog"
import { Card, CardContent, CardHeader, CardTitle } from "./ui/card"
import { Badge } from "./ui/badge"
import { Button } from "./ui/button"
import { Input } from "./ui/input"
import { Checkbox } from "./ui/checkbox"
import { Label } from "./ui/label"
import { OptionSelect } from "./option-select"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog"
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger,
} from "./ui/dropdown-menu"

type PowerAction = "start" | "shutdown" | "reboot" | "stop"

interface Notice { id: number; ok: boolean; text: string; log?: string[] }
interface Confirm { title: string; body: string; destructive?: boolean; run: () => void }

const overviewFetcher = (url: string) => fetchApi<ClusterOverview>(url)
const linksFetcher = (url: string) => fetchApi<MonitorLinks>(url)
// States with a translation; any other one Proxmox reports is shown as it is.
const GUEST_STATES = ["running", "stopped", "paused"]
const NODE_STATES = ["online", "offline", "unknown"]

const guestName = (guest: ClusterGuest) => guest.name || `${guest.type === "lxc" ? "CT" : "VM"} ${guest.vmid}`

function UsageBar({ value, label }: { value: number | null; label: string }) {
  const color = getStorageUsageColor(value ?? 0)
  return (
    <div>
      <div className="flex items-center justify-between gap-2 text-xs">
        <span className="truncate text-muted-foreground">{label}</span>
        <span className="font-mono">{value == null ? "—" : `${Math.round(value)}%`}</span>
      </div>
      <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-muted">
        <div className={`h-full rounded-full ${color.bgClass}`} style={{ width: `${value ?? 0}%` }} />
      </div>
    </div>
  )
}

function statusClass(status: string) {
  if (status === "running" || status === "online") return "bg-green-500/10 text-green-500 border-green-500/20"
  if (status === "paused" || status === "unknown") return "bg-amber-500/10 text-amber-500 border-amber-500/20"
  if (status === "offline") return "bg-red-500/10 text-red-500 border-red-500/20"
  return "bg-zinc-500/10 text-zinc-400 border-zinc-500/20"
}

function haClass(state: string | null) {
  if (state === "started") return "bg-green-500/10 text-green-500 border-green-500/20"
  if (state === "migrate" || state === "relocate") return "bg-blue-500/10 text-blue-500 border-blue-500/20"
  if (state === "error" || state === "fence" || state === "recovery") return "bg-red-500/10 text-red-500 border-red-500/20"
  if (state === "stopped") return "bg-zinc-500/10 text-zinc-400 border-zinc-500/20"
  return "bg-amber-500/10 text-amber-500 border-amber-500/20"
}

export function ClusterTab({ active }: { active: boolean }) {
  const t = useT()
  const { capabilities } = useAccess()
  const { data, error, mutate } = useSWR<ClusterOverview>("/api/cluster/overview", overviewFetcher, {
    refreshInterval: active ? 10_000 : 0, revalidateOnFocus: active, keepPreviousData: true,
  })
  // The same list the node switcher of the header reads.
  const { data: links } = useSWR<MonitorLinks>("/api/monitor-links", linksFetcher, { revalidateOnFocus: false, refreshInterval: 300000 })

  const [search, setSearch] = useState("")
  const [nodeFilter, setNodeFilter] = useState("")
  const [statusFilter, setStatusFilter] = useState("")
  const [showTemplates, setShowTemplates] = useState(false)
  const [busy, setBusy] = useState<Record<string, string>>({})
  const [notices, setNotices] = useState<Notice[]>([])
  const [confirm, setConfirm] = useState<Confirm | null>(null)
  const [migrating, setMigrating] = useState<ClusterGuest | null>(null)
  const noticeId = useRef(0)

  const notify = (ok: boolean, text: string, log?: string[]) => {
    const id = ++noticeId.current
    setNotices(list => [...list.slice(-4), { id, ok, text, log }])
    if (ok) setTimeout(() => setNotices(list => list.filter(n => n.id !== id)), 8000)
  }
  const errorText = (error: unknown) => {
    if (error instanceof TaskFailed) return error.exitstatus || t("cluster.taskFailed")
    const message = error instanceof Error ? error.message : String(error)
    if (message === "controlNotConfirmed") return t("cluster.controlNotConfirmed")
    if (message === "taskUnreadable") return t("cluster.taskUnreadable")
    return message
  }
  // One operation per guest or node at a time; the list refreshes after it.
  const run = async (key: string, label: string, subject: string, op: () => Promise<string>) => {
    setBusy(state => ({ ...state, [key]: label }))
    try {
      notify(true, await op())
    } catch (error) {
      notify(false, t("cluster.failed", { name: subject, error: errorText(error) }),
        error instanceof TaskFailed ? error.log : undefined)
    } finally {
      setBusy(state => { const { [key]: _done, ...rest } = state; return rest })
      mutate()
    }
  }

  const power = (guest: ClusterGuest, action: PowerAction) => {
    const name = guestName(guest)
    run(`guest:${guest.vmid}`, t(`cluster.busy.${action}`), name, async () => {
      const accepted = await fetchApi<{ task: string }>(`/api/vms/${guest.vmid}/control`, {
        method: "POST", body: JSON.stringify({ action }),
      })
      await waitForVmControlTask(guest.vmid, action, accepted.task)
      return t(`cluster.done.${action}`, { name })
    })
  }
  const askPower = (guest: ClusterGuest, action: PowerAction) => {
    if (action === "start") return power(guest, action)
    const name = guestName(guest)
    setConfirm({
      title: t(`cluster.confirm.${action}Title`, { name }),
      body: t(`cluster.confirm.${action}Body`),
      destructive: action === "stop",
      run: () => power(guest, action),
    })
  }
  const migrationStarted = (guest: ClusterGuest, accepted: MigrationAccepted) => {
    const name = guestName(guest)
    run(`guest:${guest.vmid}`, t("cluster.busy.migrate", { target: accepted.target }), name, async () => {
      await waitForClusterTask(accepted.task)
      return t(accepted.ha ? "cluster.done.haMigrate" : "cluster.done.migrate", { name, target: accepted.target })
    })
  }
  const askHa = (guest: ClusterGuest, managed: boolean) => {
    const name = guestName(guest)
    const state = t(guest.status === "running" ? "cluster.confirm.stateRunning" : "cluster.confirm.stateStopped")
    setConfirm({
      title: t(managed ? "cluster.confirm.haAddTitle" : "cluster.confirm.haRemoveTitle", { name }),
      body: managed ? t("cluster.confirm.haAddBody", { state }) : t("cluster.confirm.haRemoveBody"),
      destructive: !managed,
      run: () => run(`guest:${guest.vmid}`, t("cluster.busy.ha"), name, async () => {
        await fetchApi(`/api/cluster/guests/${guest.vmid}/ha`, { method: "POST", body: JSON.stringify({ managed }) })
        return t(managed ? "cluster.done.haAdd" : "cluster.done.haRemove", { name })
      }),
    })
  }
  const askMaintenance = (node: ClusterNode, enabled: boolean) => {
    setConfirm({
      title: t(enabled ? "cluster.confirm.maintenanceOnTitle" : "cluster.confirm.maintenanceOffTitle", { node: node.name }),
      body: t(enabled ? "cluster.confirm.maintenanceOnBody" : "cluster.confirm.maintenanceOffBody"),
      destructive: enabled,
      run: () => run(`node:${node.name}`, t("cluster.busy.maintenance"), node.name, async () => {
        await fetchApi(`/api/cluster/nodes/${encodeURIComponent(node.name)}/maintenance`, {
          method: "POST", body: JSON.stringify({ enabled }),
        })
        return t(enabled ? "cluster.done.maintenanceOn" : "cluster.done.maintenanceOff", { node: node.name })
      }),
    })
  }

  // A node filter for a node that left the cluster would hide every guest.
  useEffect(() => {
    if (nodeFilter && data && !data.nodes.some(node => node.name === nodeFilter)) setNodeFilter("")
  }, [data, nodeFilter])

  const nodesByName = useMemo(() => new Map((data?.nodes || []).map(node => [node.name, node])), [data])
  const guests = useMemo(() => {
    const query = search.trim().toLowerCase()
    return (data?.guests || []).filter(guest => {
      if (guest.template && !showTemplates) return false
      if (nodeFilter && guest.node !== nodeFilter) return false
      if (statusFilter === "running" && guest.status !== "running") return false
      if (statusFilter === "stopped" && guest.status === "running") return false
      if (statusFilter === "ha" && !guest.ha) return false
      if (!query) return true
      return String(guest.vmid).includes(query) || (guest.name || "").toLowerCase().includes(query)
        || guest.tags.some(tag => tag.toLowerCase().includes(query))
    })
  }, [data, search, nodeFilter, statusFilter, showTemplates])

  if (!data) {
    return error
      ? <Card className="border-red-500/20 bg-red-500/10"><CardContent className="p-6 text-red-500" role="alert">
          {t("cluster.loadFailed", { error: error instanceof Error ? error.message : String(error) })}
        </CardContent></Card>
      : <p role="status" className="flex items-center gap-2 p-6 text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" /> {t("cluster.loading")}
        </p>
  }

  const { cluster, nodes, ha } = data
  const quorate = cluster.quorate !== false
  const online = nodes.filter(node => node.status === "online")
  const cores = online.reduce((sum, node) => sum + (node.maxcpu || 0), 0)
  const cpuUsed = online.reduce((sum, node) => sum + (node.cpu || 0) * (node.maxcpu || 0), 0)
  const memUsed = online.reduce((sum, node) => sum + (node.mem || 0), 0)
  const memTotal = online.reduce((sum, node) => sum + (node.maxmem || 0), 0)
  const real = data.guests.filter(guest => !guest.template)
  const running = real.filter(guest => guest.status === "running").length
  const canAct = capabilities.guests && quorate
  const selfName = links?.self.name || cluster.local_node || ""

  const monitorOf = (node: ClusterNode) => {
    if (node.local || !links) return null
    const link = links.links.find(row => row.key === `cluster:${node.name}`)
    return link ? linkHref(link, links, selfName) : null
  }

  const uptime = (seconds: number | null) => {
    if (!seconds) return "—"
    const days = Math.floor(seconds / 86400)
    const hours = Math.floor((seconds % 86400) / 3600)
    if (days > 0) return `${t("vmLxc.layout.uptimeDay", { count: days })} ${t("vmLxc.layout.uptimeHour", { count: hours })}`
    if (hours > 0) return t("vmLxc.layout.uptimeHour", { count: hours })
    return t("vmLxc.layout.uptimeMinute", { count: Math.max(1, Math.floor(seconds / 60)) })
  }

  return (
    <div className="space-y-4 md:space-y-6">
      {!quorate && (
        <div role="alert" className="flex items-center gap-2 rounded-md border border-red-500/20 bg-red-500/10 p-3 text-sm text-red-500">
          <AlertTriangle className="h-4 w-4 shrink-0" /> {t("cluster.noQuorum")}
        </div>
      )}

      {notices.length > 0 && (
        <div className="space-y-2" aria-live="polite">
          {notices.map(notice => (
            <div key={notice.id} className={`rounded-md border p-3 text-sm ${notice.ok
              ? "border-green-500/20 bg-green-500/10 text-green-600 dark:text-green-400"
              : "border-red-500/20 bg-red-500/10 text-red-500"}`}>
              <div className="flex items-start gap-2">
                {notice.ok ? <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" /> : <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />}
                <span className="flex-1">{notice.text}</span>
                <button type="button" aria-label={t("cluster.dismiss")} className="opacity-70 hover:opacity-100"
                  onClick={() => setNotices(list => list.filter(n => n.id !== notice.id))}>
                  <X className="h-4 w-4" />
                </button>
              </div>
              {notice.log && notice.log.length > 0 && (
                <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded bg-black/30 p-2 font-mono text-xs text-zinc-300">
                  {notice.log.join("\n")}
                </pre>
              )}
            </div>
          ))}
        </div>
      )}

      {/* The cluster at a glance. */}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4 xl:gap-6">
        <Card className="border-border bg-card">
          <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
            <CardTitle className="text-sm font-medium text-muted-foreground">{t("cluster.title")}</CardTitle>
            <Layers className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent className="space-y-2">
            <p className="truncate text-xl font-semibold">{cluster.name || "—"}</p>
            <div className="flex flex-wrap gap-2">
              <Badge variant="outline" className={quorate ? statusClass("online") : statusClass("offline")}>
                {quorate ? t("cluster.quorate") : t("cluster.notQuorate")}
              </Badge>
              <Badge variant="outline" className="border-border">
                {t("cluster.nodesOnline", { online: cluster.nodes_online ?? online.length, total: cluster.nodes_total ?? nodes.length })}
              </Badge>
            </div>
          </CardContent>
        </Card>
        <Card className="border-border bg-card">
          <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
            <CardTitle className="text-sm font-medium text-muted-foreground">{t("cluster.guests")}</CardTitle>
            <Boxes className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent className="space-y-1">
            <p className="text-xl font-semibold">{t("cluster.guestsRunning", { running, total: real.length })}</p>
            <p className="text-sm text-muted-foreground">
              {t("cluster.vmsCts", { vms: real.filter(g => g.type === "qemu").length, cts: real.filter(g => g.type === "lxc").length })}
            </p>
          </CardContent>
        </Card>
        <Card className="border-border bg-card">
          <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
            <CardTitle className="text-sm font-medium text-muted-foreground">{t("cluster.resources")}</CardTitle>
            <Cpu className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent className="space-y-2">
            <UsageBar value={percent(cpuUsed, cores)} label={t("cluster.cpuCores", { cores })} />
            <UsageBar value={percent(memUsed, memTotal)} label={t("cluster.memoryOf", { used: formatBytes(memUsed), total: formatBytes(memTotal) })} />
          </CardContent>
        </Card>
        <Card className="border-border bg-card">
          <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
            <CardTitle className="text-sm font-medium text-muted-foreground">{t("cluster.ha")}</CardTitle>
            <ShieldCheck className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent className="space-y-1">
            <p className="text-xl font-semibold">
              {ha.error ? t("cluster.haUnavailable") : ha.configured ? t("cluster.haResources", { count: real.filter(g => g.ha).length }) : t("cluster.haNotConfigured")}
            </p>
            {ha.master && <p className="text-sm text-muted-foreground">{t("cluster.haMaster", { node: ha.master })}</p>}
          </CardContent>
        </Card>
      </div>

      {/* One card per node. */}
      <section aria-labelledby="cluster-nodes" className="space-y-3">
        <h2 id="cluster-nodes" className="text-lg font-semibold">{t("cluster.nodesTitle")}</h2>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 2xl:grid-cols-3">
          {nodes.map(node => {
            const monitor = monitorOf(node)
            const maintenance = !!node.ha && (node.ha.maintenance || node.ha.maintenance_requested)
            const nodeBusy = busy[`node:${node.name}`]
            const selected = nodeFilter === node.name
            return (
              <Card key={node.name} className={`border-border bg-card ${selected ? "ring-2 ring-blue-500" : ""}`}>
                <CardContent className="space-y-3 p-4">
                  <div className="flex items-start justify-between gap-2">
                    <button type="button" className="min-w-0 text-left" onClick={() => setNodeFilter(selected ? "" : node.name)}
                      aria-pressed={selected} title={t("cluster.showGuestsOf", { node: node.name })}>
                      <span className="flex items-center gap-2">
                        <Server className="h-4 w-4 shrink-0 text-muted-foreground" />
                        <span className="truncate font-semibold">{node.name}</span>
                      </span>
                      <span className="block truncate font-mono text-xs text-muted-foreground">{node.ip || "—"}</span>
                    </button>
                    <div className="flex flex-wrap justify-end gap-1">
                      {node.local && <Badge variant="outline" className="border-blue-500/20 bg-blue-500/10 text-blue-500">{t("cluster.thisNode")}</Badge>}
                      {maintenance && (
                        <Badge variant="outline" className="border-amber-500/20 bg-amber-500/10 text-amber-500">
                          {node.ha?.maintenance ? t("cluster.maintenance") : t("cluster.enteringMaintenance")}
                        </Badge>
                      )}
                      <Badge variant="outline" className={statusClass(node.status)}>
                        {NODE_STATES.includes(node.status) ? t(`cluster.nodeStatus.${node.status}`) : node.status}
                      </Badge>
                    </div>
                  </div>
                  {node.status === "online" ? (
                    <div className="space-y-2">
                      <UsageBar value={percent((node.cpu || 0) * (node.maxcpu || 0), node.maxcpu)} label={t("cluster.cpuCores", { cores: node.maxcpu || 0 })} />
                      <UsageBar value={percent(node.mem, node.maxmem)} label={t("cluster.memoryOf", { used: formatBytes(node.mem || 0), total: formatBytes(node.maxmem || 0) })} />
                    </div>
                  ) : <p className="text-sm text-muted-foreground">{t("cluster.noNodeData")}</p>}
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                    <span>{t("cluster.nodeGuests", { running: node.guests.running, total: node.guests.total })}</span>
                    {node.status === "online" && <span>{t("cluster.uptime", { uptime: uptime(node.uptime) })}</span>}
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {monitor && (
                      <Button size="sm" variant="outline" className="gap-1.5" onClick={() => {
                        if (monitor.native) window.open(monitor.href, "_blank", "noopener,noreferrer")
                        else window.location.assign(monitor.href)
                      }}>
                        <ExternalLink className="h-3.5 w-3.5" /> {t("cluster.openMonitor")}
                      </Button>
                    )}
                    {/* The node's own LRM carries out the mode: an offline node only
                        offers to end a maintenance it is already in. */}
                    {capabilities.admin && quorate && ha.configured && !ha.error
                      && (node.status === "online" || maintenance) && (
                      <Button size="sm" variant="outline" className="gap-1.5" disabled={!!nodeBusy}
                        onClick={() => askMaintenance(node, !maintenance)}>
                        {nodeBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Wrench className="h-3.5 w-3.5" />}
                        {nodeBusy || (maintenance ? t("cluster.leaveMaintenance") : t("cluster.enterMaintenance"))}
                      </Button>
                    )}
                  </div>
                </CardContent>
              </Card>
            )
          })}
        </div>
      </section>

      {/* Every guest of the cluster. */}
      <section aria-labelledby="cluster-guests" className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="cluster-guests" className="text-lg font-semibold">{t("cluster.guestsTitle")}</h2>
          <span className="text-xs text-muted-foreground">{t("cluster.shown", { shown: guests.length, total: data.guests.length })}</span>
        </div>
        <div className="flex flex-col gap-2 md:flex-row md:items-center">
          <div className="relative md:w-72">
            <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
            <Input value={search} onChange={event => setSearch(event.target.value)} className="pl-8"
              placeholder={t("cluster.search")} aria-label={t("cluster.search")} />
          </div>
          <OptionSelect value={nodeFilter} onChange={setNodeFilter} className="md:w-44" ariaLabel={t("cluster.columns.node")}
            options={[{ value: "", label: t("cluster.allNodes") }, ...nodes.map(node => ({ value: node.name, label: node.name }))]} />
          <OptionSelect value={statusFilter} onChange={setStatusFilter} className="md:w-44" ariaLabel={t("cluster.columns.status")}
            options={[{ value: "", label: t("cluster.allStatuses") }, { value: "running", label: t("cluster.guestStatus.running") },
              { value: "stopped", label: t("cluster.guestStatus.stopped") }, { value: "ha", label: t("cluster.haManaged") }]} />
          <div className="flex items-center gap-2">
            <Checkbox id="cluster-templates" checked={showTemplates} onCheckedChange={value => setShowTemplates(value === true)} />
            <Label htmlFor="cluster-templates" className="font-normal">{t("cluster.showTemplates")}</Label>
          </div>
        </div>

        {/* Relative, so the screen-reader-only header of the actions column is
            clipped with the table instead of widening the page on a phone. */}
        <div className="relative overflow-x-auto rounded-md border border-border">
          <table className="w-full min-w-[640px] text-sm">
            <thead className="bg-muted/40 text-left text-xs text-muted-foreground">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">{t("cluster.columns.id")}</th>
                <th scope="col" className="px-3 py-2 font-medium">{t("cluster.columns.name")}</th>
                <th scope="col" className="px-3 py-2 font-medium">{t("cluster.columns.node")}</th>
                <th scope="col" className="px-3 py-2 font-medium">{t("cluster.columns.status")}</th>
                <th scope="col" className="hidden px-3 py-2 font-medium lg:table-cell">{t("cluster.columns.cpu")}</th>
                <th scope="col" className="hidden px-3 py-2 font-medium lg:table-cell">{t("cluster.columns.memory")}</th>
                <th scope="col" className="px-3 py-2 font-medium">{t("cluster.columns.ha")}</th>
                {capabilities.guests && <th scope="col" className="px-3 py-2 text-right font-medium"><span className="sr-only">{t("cluster.columns.actions")}</span></th>}
              </tr>
            </thead>
            <tbody>
              {guests.length === 0 && (
                <tr><td colSpan={8} className="px-3 py-6 text-center text-muted-foreground">{t("cluster.empty")}</td></tr>
              )}
              {guests.map(guest => {
                const name = guestName(guest)
                const nodeUp = nodesByName.get(guest.node)?.status === "online"
                const guestBusy = busy[`guest:${guest.vmid}`]
                const isRunning = guest.status === "running"
                const cpu = isRunning ? percent((guest.cpu || 0) * (guest.maxcpu || 0), guest.maxcpu) : null
                const mem = isRunning ? percent(guest.mem, guest.maxmem) : null
                const otherOnline = online.some(other => other.name !== guest.node)
                return (
                  <tr key={guest.vmid} className="border-t border-border">
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-xs">
                      <span className="text-muted-foreground">{guest.type === "lxc" ? "CT" : "VM"}</span> {guest.vmid}
                    </td>
                    <td className="max-w-[16rem] px-3 py-2">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate font-medium">{name}</span>
                        {guest.template && <Badge variant="outline" className="border-border text-[10px]">{t("cluster.template")}</Badge>}
                        {guest.lock && (
                          <span title={t("cluster.locked", { lock: guest.lock })} className="text-amber-500">
                            <Lock className="h-3.5 w-3.5" aria-label={t("cluster.locked", { lock: guest.lock })} />
                          </span>
                        )}
                      </div>
                      {guest.tags.length > 0 && (
                        <div className="mt-1 flex flex-wrap gap-1">
                          {guest.tags.slice(0, 4).map(tag => {
                            const color = tagToColor(tag)
                            return <span key={tag} className="rounded px-1.5 text-[10px]" style={{ background: color.bg, color: color.fg }}>{tag}</span>
                          })}
                        </div>
                      )}
                    </td>
                    <td className="px-3 py-2">
                      <button type="button" className="hover:underline" onClick={() => setNodeFilter(guest.node)}>{guest.node}</button>
                    </td>
                    <td className="px-3 py-2">
                      {guestBusy ? (
                        <span className="flex items-center gap-1.5 whitespace-nowrap text-blue-500" role="status">
                          <Loader2 className="h-3.5 w-3.5 animate-spin" /> {guestBusy}
                        </span>
                      ) : (
                        <Badge variant="outline" className={statusClass(guest.status)}>
                          {GUEST_STATES.includes(guest.status) ? t(`cluster.guestStatus.${guest.status}`) : guest.status}
                        </Badge>
                      )}
                    </td>
                    <td className="hidden px-3 py-2 font-mono text-xs lg:table-cell">{cpu == null ? "—" : `${cpu.toFixed(1)}%`}</td>
                    <td className="hidden whitespace-nowrap px-3 py-2 font-mono text-xs lg:table-cell">
                      {mem == null ? "—" : `${formatBytes(guest.mem || 0)} / ${formatBytes(guest.maxmem || 0)}`}
                    </td>
                    <td className="px-3 py-2">
                      {guest.ha
                        ? <Badge variant="outline" className={haClass(guest.ha.state)}>{guest.ha.state || guest.ha.requested}</Badge>
                        : <span className="text-muted-foreground">—</span>}
                    </td>
                    {capabilities.guests && (
                      <td className="px-3 py-2 text-right">
                        {!guest.template && (
                          // Not modal: its items open dialogs, and a modal menu that hides the
                          // page while a dialog does the same left the page hidden after both.
                          <DropdownMenu modal={false}>
                            <DropdownMenuTrigger asChild>
                              <Button size="icon" variant="ghost" className="h-8 w-8" disabled={!!guestBusy || !nodeUp}
                                aria-label={t("cluster.actionsFor", { name })}>
                                <MoreHorizontal className="h-4 w-4" />
                              </Button>
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end" className="w-52">
                              <DropdownMenuLabel className="truncate text-xs text-muted-foreground">{name}</DropdownMenuLabel>
                              {isRunning ? <>
                                <DropdownMenuItem onSelect={() => askPower(guest, "shutdown")}><Power className="mr-2 h-4 w-4" />{t("cluster.actions.shutdown")}</DropdownMenuItem>
                                <DropdownMenuItem onSelect={() => askPower(guest, "reboot")}><RotateCw className="mr-2 h-4 w-4" />{t("cluster.actions.reboot")}</DropdownMenuItem>
                                <DropdownMenuItem onSelect={() => askPower(guest, "stop")} className="text-red-500 focus:text-red-500"><Square className="mr-2 h-4 w-4" />{t("cluster.actions.stop")}</DropdownMenuItem>
                              </> : (
                                <DropdownMenuItem onSelect={() => askPower(guest, "start")}><Play className="mr-2 h-4 w-4" />{t("cluster.actions.start")}</DropdownMenuItem>
                              )}
                              {canAct && <>
                                <DropdownMenuSeparator />
                                <DropdownMenuItem disabled={!otherOnline} onSelect={() => setMigrating(guest)}>
                                  <ArrowRightLeft className="mr-2 h-4 w-4" />{t("cluster.actions.migrate")}
                                </DropdownMenuItem>
                                {guest.ha
                                  ? <DropdownMenuItem onSelect={() => askHa(guest, false)}><ShieldOff className="mr-2 h-4 w-4" />{t("cluster.actions.haRemove")}</DropdownMenuItem>
                                  : <DropdownMenuItem onSelect={() => askHa(guest, true)}><ShieldCheck className="mr-2 h-4 w-4" />{t("cluster.actions.haAdd")}</DropdownMenuItem>}
                              </>}
                            </DropdownMenuContent>
                          </DropdownMenu>
                        )}
                      </td>
                    )}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        {data.truncated && <p className="text-xs text-amber-500">{t("cluster.truncated")}</p>}
        <p className="text-xs text-muted-foreground">
          {t("cluster.updated", { time: new Date(data.observed_at * 1000).toLocaleTimeString() })}
        </p>
      </section>

      <ClusterMigrateDialog guest={migrating} onClose={() => setMigrating(null)} onStarted={migrationStarted} />

      <Dialog open={confirm !== null} onOpenChange={open => { if (!open) setConfirm(null) }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{confirm?.title}</DialogTitle>
            <DialogDescription>{confirm?.body}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" className={cancelButtonClass} onClick={() => setConfirm(null)}>{t("cluster.cancel")}</Button>
            <Button className={confirm?.destructive ? "bg-red-600 text-white hover:bg-red-700" : "bg-blue-500 text-white hover:bg-blue-600"}
              onClick={() => { const action = confirm?.run; setConfirm(null); action?.() }}>
              {t("cluster.confirmButton")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
