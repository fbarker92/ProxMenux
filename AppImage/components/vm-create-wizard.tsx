"use client"

import { useEffect, useRef, useState, type ComponentProps, type FormEvent, type ReactNode } from "react"
import { ArrowLeft, ArrowRight, Check, Circle, ClipboardCheck, Cpu, HardDrive, Info, Loader2, Monitor, Network, Plus, Server, TriangleAlert, X } from "lucide-react"
import { fetchApi } from "../lib/api-config"
import { useT } from "../lib/i18n/provider"
import { Button } from "./ui/button"
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "./ui/dialog"
import { Input } from "./ui/input"
import { Switch } from "./ui/switch"
import { Choice } from "./plain-lxc-wizard"

const API = "/api/vm-create/v1"
// The operation being followed, so a reopened dialog shows it again.
const RECEIPT = "proxmenux.vmCreate.operation.v1"
const groups = [
  { key: "general", icon: Server },
  { key: "system", icon: Cpu },
  { key: "resources", icon: HardDrive },
  { key: "network", icon: Network },
  { key: "review", icon: ClipboardCheck },
]
const primary = "bg-blue-500 hover:bg-blue-600 text-white"
const switchClass = "data-[state=checked]:bg-blue-600 data-[state=unchecked]:bg-input border border-border"
// Prefix of VLAN interface rows in the network choice; bridge names never contain ":".
const VLAN = "vlan:"
const NAME = /^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,61}[A-Za-z0-9])?$/
const OSTYPES = ["l26", "win11", "win10", "other"] as const
const CPU_TYPES = ["x86-64-v2-AES", "x86-64-v3", "host", "kvm64"]
const ERRORS = new Set(["invalid_field", "vmid_in_use", "iso_unavailable", "storage_unavailable", "bridge_unavailable",
  "pve_unavailable", "operation_unknown", "storage_unavailable_browser"])
// The step that holds each field the node can refuse.
const FIELD_STEP: [string, number][] = [["machine", 1], ["bios", 1], ["tpm", 1], ["cpu", 1], ["agent", 1],
  ["cores", 2], ["memory_mib", 2], ["disk", 2], ["network", 3]]

type OsType = typeof OSTYPES[number]
type Context = {
  node: string
  next_vmid: number
  limits: { cores: number; memory_mib: number }
  isos: string[]
  storages: Record<string, { type: string; available_bytes: number }>
  // SDN VNets are listed as bridges with type "vnet": the VNet applies its own tag.
  bridges: Record<string, { type: string; vlan_supported: boolean; zone?: string; tag?: number; alias?: string }>
  // Host VLAN interfaces: each stands for its bridge, with the tag when tagged.
  vlans: Record<string, { vlan_id: number; bridge: string; tagged: boolean }>
}
type Draft = {
  vmid: string; name: string; ostype: OsType; iso: string; virtioIso: string
  machine: "q35" | "pc"; bios: "seabios" | "ovmf"; tpm: boolean; cpu: string; agent: boolean
  cores: string; memory: string; storage: string; size: string; bus: "scsi" | "virtio" | "sata"; discard: boolean; ssd: boolean
  bridge: string; vlan: string; vlanInterface: string; model: "virtio" | "e1000e"; firewall: boolean
  onboot: boolean; start: boolean
}
type Operation = {
  id: string; node: string; vmid: number; name: string; steps: string[]; phase: string
  status: "running" | "succeeded" | "failed" | "partial"; reason: string | null; warned: string[]; log: Record<string, string[]>
}

const windows = (ostype: OsType) => ostype === "win11" || ostype === "win10"

// What the OS type brings with it, as the Proxmox GUI and the console wizard choose.
function osDefaults(ostype: OsType): Pick<Draft, "machine" | "bios" | "tpm" | "memory" | "size"> {
  if (ostype === "win11") return { machine: "q35", bios: "ovmf", tpm: true, memory: "4096", size: "64" }
  if (ostype === "win10") return { machine: "q35", bios: "ovmf", tpm: false, memory: "4096", size: "64" }
  if (ostype === "other") return { machine: "pc", bios: "seabios", tpm: false, memory: "2048", size: "32" }
  return { machine: "q35", bios: "seabios", tpm: false, memory: "2048", size: "32" }
}

function initialDraft(context: Context): Draft {
  const bridge = "vmbr0" in context.bridges ? "vmbr0" : Object.keys(context.bridges)[0] ?? ""
  return {
    vmid: String(context.next_vmid), name: "", ostype: "l26", iso: "", virtioIso: "",
    ...osDefaults("l26"), cpu: CPU_TYPES[0], agent: true, cores: "2",
    storage: "local-lvm" in context.storages ? "local-lvm" : Object.keys(context.storages)[0] ?? "",
    bus: "scsi", discard: true, ssd: true,
    bridge, vlan: "", vlanInterface: "", model: "virtio", firewall: true, onboot: false, start: true,
  }
}

function specFor(draft: Draft) {
  return {
    vmid: Number(draft.vmid), name: draft.name.trim(), ostype: draft.ostype, iso: draft.iso,
    ...(windows(draft.ostype) && draft.virtioIso && { virtio_iso: draft.virtioIso }),
    machine: draft.machine, bios: draft.bios, tpm: draft.tpm, cpu: draft.cpu, agent: draft.agent,
    cores: Number(draft.cores), memory_mib: Number(draft.memory),
    disk: { storage: draft.storage, size_gib: Number(draft.size), bus: draft.bus, discard: draft.discard,
      ssd: draft.bus !== "virtio" && draft.ssd },
    network: draft.bridge ? { bridge: draft.bridge, ...(draft.vlan && { vlan_tag: Number(draft.vlan) }),
      model: draft.model, firewall: draft.firewall } : null,
    onboot: draft.onboot, start: draft.start,
  }
}

function errorOf(error: unknown) {
  const body = (error as { body?: { error?: string; field?: string } })?.body
  return { code: body?.error ?? "unavailable", field: body?.field ?? undefined }
}

function isoName(volume: string) {
  return volume.split("/").pop() ?? volume
}

// Opened by its own button next to "Create LXC".
export function VmCreate({ onCreated, onOpenConsole }: {
  onCreated: () => void
  onOpenConsole?: (vmid: number, name: string) => void
}) {
  const t = useT()
  const [open, setOpen] = useState(false)
  const [editing, setEditing] = useState(false)

  return <Dialog open={open} onOpenChange={setOpen}>
    <DialogTrigger asChild>
      <Button className="w-full shrink-0 sm:w-auto" size="sm" variant="secondary">
        <Plus className="mr-1.5 h-4 w-4" aria-hidden="true" />{t("vmCreate.create")}
      </Button>
    </DialogTrigger>
    {/* Until Review the dialog is a form being edited: brighter behind, the
        fields sunken (the project's edit-mode contrast). */}
    <DialogContent className={`max-h-[90dvh] w-[calc(100%_-_2rem)] max-w-2xl overflow-y-auto p-4 sm:p-6 ${editing
      ? "bg-accent [&_input:not([readonly])]:bg-background [&_[role=combobox]]:bg-background" : ""}`}>
      <DialogHeader className="pr-6">
        <DialogTitle className="flex items-center gap-2">
          <Monitor className="h-5 w-5 shrink-0 text-blue-500" aria-hidden="true" />{t("vmCreate.create")}
        </DialogTitle>
        <DialogDescription>{t("vmCreate.description")}</DialogDescription>
      </DialogHeader>
      {open && <VmCreateWizard onCreated={onCreated} onEditing={setEditing}
        onOpenConsole={onOpenConsole && ((vmid, name) => { setOpen(false); onOpenConsole(vmid, name) })} />}
    </DialogContent>
  </Dialog>
}

function VmCreateWizard({ onCreated, onEditing, onOpenConsole }: {
  onCreated: () => void; onEditing: (editing: boolean) => void
  onOpenConsole?: (vmid: number, name: string) => void
}) {
  const translate = useT()
  const t = (key: string) => translate("vmCreate." + key)
  const [context, setContext] = useState<Context | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [step, setStep] = useState(0)
  const [operationId, setOperationId] = useState<string | null>(null)
  const [operation, setOperation] = useState<Operation | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [refresh, setRefresh] = useState(0)
  const notified = useRef(false)
  const onCreatedRef = useRef(onCreated)
  onCreatedRef.current = onCreated

  useEffect(() => {
    const controller = new AbortController()
    try {
      const saved = sessionStorage.getItem(RECEIPT)
      if (saved) {
        setOperationId(saved)
        return
      }
    } catch {
      setError("storage_unavailable_browser")
      return
    }
    fetchApi<Context>(API + "/context", { signal: controller.signal }).then(data => {
      setContext(data)
      setDraft(initialDraft(data))
    }).catch(failure => { if (!controller.signal.aborted) setError(errorOf(failure).code) })
    return () => controller.abort()
  }, [refresh])

  const editing = Boolean(context && draft && !operationId && step < 4)
  useEffect(() => { onEditing(editing) }, [editing, onEditing])

  const state = operation?.status
  useEffect(() => {
    // Proxmox works in the background; its steps are read meanwhile.
    if (!operationId || (state && state !== "running")) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll() {
      try {
        const data = await fetchApi<Operation>(`${API}/status/${operationId}`, { signal: controller.signal })
        if (controller.signal.aborted) return
        setOperation(data)
        setError("")
        if (data.status === "running") timer = setTimeout(poll, 1500)
      } catch (failure) {
        if (controller.signal.aborted) return
        const code = errorOf(failure).code
        setError(code)
        if (code !== "operation_unknown") timer = setTimeout(poll, 5000)
      }
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [operationId, state])

  useEffect(() => {
    if ((state === "succeeded" || state === "partial") && !notified.current) {
      notified.current = true
      onCreatedRef.current()
    }
  }, [state])

  function update(patch: Partial<Draft>) {
    setError("")
    setDraft(current => current && { ...current, ...patch })
  }

  function chooseOs(ostype: OsType) {
    if (!draft || !context) return
    const virtio = windows(ostype)
      ? draft.virtioIso || context.isos.find(iso => /virtio/i.test(isoName(iso))) || "" : ""
    update({ ostype, ...osDefaults(ostype), virtioIso: virtio })
  }

  function next(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || !context || !draft) return
    if (step === 0 && (!NAME.test(draft.name.trim()) || !draft.vmid)) {
      setError("invalid_field")
      return
    }
    if (step === 2 && !draft.storage) {
      setError("storage_unavailable")
      return
    }
    if (step < 4) {
      setError("")
      setStep(step + 1)
      return
    }
    void create()
  }

  async function create() {
    if (busy || !draft) return
    setBusy(true)
    setError("")
    try {
      const started = await fetchApi<Operation>(API + "/create", {
        method: "POST", body: JSON.stringify({ spec: specFor(draft), confirmed: true }),
      })
      try {
        sessionStorage.setItem(RECEIPT, started.id)
      } catch {
        // Without session storage the view still follows it while open.
      }
      notified.current = false
      setOperation(started)
      setOperationId(started.id)
    } catch (failure) {
      const { code, field } = errorOf(failure)
      setError(code)
      // Back to the step that holds what the node refused.
      if (field) setStep(FIELD_STEP.find(([prefix]) => field.startsWith(prefix))?.[1] ?? 0)
    } finally {
      setBusy(false)
    }
  }

  function clearResult() {
    try { sessionStorage.removeItem(RECEIPT) } catch { /* nothing kept */ }
    setOperation(null)
    setOperationId(null)
    setContext(null)
    setDraft(null)
    setStep(0)
    setError("")
    notified.current = false
    setRefresh(value => value + 1)
  }

  const errorMessage = error && <p role="alert" className="rounded-md border border-destructive/40 p-2 text-sm text-destructive">
    {t("error." + (ERRORS.has(error) ? error : "unavailable"))}
  </p>

  if (operationId) {
    const final = Boolean(state && state !== "running")
    const tone = state === "succeeded" ? "border-green-500/40 text-green-600 dark:text-green-400"
      : state === "failed" ? "border-destructive/40 text-destructive"
        : state === "partial" ? "border-amber-500/40 text-amber-600 dark:text-amber-400" : "border-border text-muted-foreground"
    return <div className="space-y-3">
      <div className="rounded-lg border border-border bg-card p-3 sm:p-4">
        {operation && <div className="mb-3 border-b border-border pb-3">
          <p className="break-all font-semibold">VM {operation.vmid} · {operation.name}</p>
          <p className="text-xs text-muted-foreground">{operation.node}</p>
        </div>}
        <Progress operation={operation} t={t} />
      </div>
      {final && <p role="status" className={`rounded-md border p-2 text-sm ${tone}`}>{t("status." + state)}</p>}
      {state === "succeeded" && <p className="text-sm text-muted-foreground">{t("nextSteps")}</p>}
      {errorMessage}
      <div className="flex flex-wrap justify-end gap-2">
        <DialogClose asChild><Button type="button" variant="outline">{t("close")}</Button></DialogClose>
        {operation && state === "succeeded" && operation.steps.includes("start") && onOpenConsole &&
          <Button type="button" variant="outline" onClick={() => {
            try { sessionStorage.removeItem(RECEIPT) } catch { /* nothing kept */ }
            onOpenConsole(operation.vmid, operation.name)
          }}>
            <Monitor className="mr-1.5 h-4 w-4" aria-hidden="true" />{t("openConsole")}
          </Button>}
        {(final || error === "operation_unknown") &&
          <Button type="button" className={primary} onClick={clearResult}>{t("newDraft")}</Button>}
      </div>
    </div>
  }

  if (!context || !draft) return <div className="space-y-3">
    {errorMessage || <p role="status" className="text-sm text-muted-foreground">{t("loading")}</p>}
    {error && <Button type="button" variant="outline" onClick={() => { setError(""); setRefresh(value => value + 1) }}>{t("retry")}</Button>}
  </div>

  const field = (key: string, child: ReactNode, help?: string) => <label className="block space-y-1 text-sm">
    <span>{t(key)}</span>{child}
    {help && <span className="block text-xs text-muted-foreground">{help}</span>}
  </label>
  const input = (name: "vmid" | "name" | "cores" | "memory" | "size" | "vlan", label: string,
    options: ComponentProps<typeof Input> = {}) =>
    field(label, <Input value={draft[name]} onChange={event => update({ [name]: event.target.value })} {...options} />)
  const check = (key: "tpm" | "agent" | "discard" | "ssd" | "firewall" | "onboot" | "start", label: string, disabled = false) =>
    <label className={`flex items-center gap-3 text-sm ${disabled ? "opacity-50" : ""}`}>
      <Switch className={switchClass} checked={draft[key] && !disabled} disabled={disabled}
        onCheckedChange={checked => update({ [key]: checked })} />
      {t(label)}
    </label>
  const number = (min: number, max: number) => ({ type: "number", min, max, step: 1, required: true })
  const isoOptions = context.isos.map(iso => ({ value: iso, label: isoName(iso) + ` · ${iso.split(":")[0]}` }))
  // Only a VLAN interface that still maps to the drafted bridge stays selected.
  const vlanInterface = context.vlans[draft.vlanInterface]?.bridge === draft.bridge ? draft.vlanInterface : ""
  const bridgeInfo = context.bridges[draft.bridge]
  const storage = context.storages[draft.storage]
  const yesNo = (enabled: boolean) => t(enabled ? "yes" : "no")
  const isWindows = windows(draft.ostype)
  const notes = [
    !draft.iso && "noIso",
    isWindows && !draft.virtioIso && (draft.bus !== "sata" || draft.model === "virtio") && "virtioDrivers",
    draft.ostype === "win11" && (draft.bios !== "ovmf" || !draft.tpm) && "win11Requirements",
    storage && storage.available_bytes > 0 && Number(draft.size) * 2 ** 30 > storage.available_bytes && "diskSpace",
    draft.cpu === "host" && "hostCpu",
  ].filter(Boolean) as string[]
  const rows: [string, ...string[]][] = [
    [t("general"), `${context.node} · VM ${draft.vmid} · ${draft.name.trim()}`, t("os_" + draft.ostype),
      `${t("iso")} · ${draft.iso ? isoName(draft.iso) : t("noIsoChoice")}`,
      isWindows && draft.virtioIso ? `${t("virtioIso")} · ${isoName(draft.virtioIso)}` : "",
      `${t("onboot")} · ${yesNo(draft.onboot)} / ${t("start")} · ${yesNo(draft.start)}`],
    [t("system"), `${draft.machine === "q35" ? "q35" : "i440fx"} · ${draft.bios === "ovmf" ? "OVMF (UEFI)" : "SeaBIOS"}`,
      `TPM 2.0 · ${yesNo(draft.tpm)} / ${t("agent")} · ${yesNo(draft.agent)}`, `${t("cpuType")} · ${draft.cpu}`],
    [t("resources"), `${t("cores")} · ${draft.cores} / RAM · ${draft.memory} MiB`,
      `${draft.bus.toUpperCase()} · ${draft.storage} · ${draft.size} GiB`],
    [t("network"), draft.bridge ? [draft.bridge, draft.vlan && `VLAN ${draft.vlan}`, draft.model,
      draft.firewall && t("firewall")].filter(Boolean).join(" · ") : t("noNetwork")],
  ]

  return <>
    <ol className="grid grid-cols-5 gap-1" aria-label={t("steps")}>
      {groups.map(({ key, icon: Icon }, index) => <li key={key} aria-current={index === step ? "step" : undefined}
        className={`flex min-w-0 flex-col items-center gap-1 rounded-md px-0.5 py-2 text-center text-[10px] sm:px-1 sm:text-xs ${step === index ? "bg-blue-500/10 font-medium text-blue-600 dark:text-blue-400" : "text-muted-foreground"}`}>
        <Icon className="h-4 w-4" aria-hidden="true" />{t(key)}
      </li>)}
    </ol>
    <form className="space-y-3" onSubmit={next}>
      <fieldset disabled={busy} className="space-y-3">
        {step === 0 && <>
          <div className="grid gap-3 sm:grid-cols-2">
            {field("node", <Input readOnly value={context.node} />)}
            {input("vmid", "vmid", number(100, 999999999))}
          </div>
          {input("name", "name", { required: true, maxLength: 63, placeholder: "debian-12" })}
          {field("ostype", <Choice value={draft.ostype} label={t("ostype")} onChange={value => chooseOs(value as OsType)}
            options={OSTYPES.map(os => ({ value: os, label: t("os_" + os) }))} />)}
          {field("iso", <Choice value={draft.iso} label={t("iso")} onChange={iso => update({ iso })}
            empty={t("noIsoChoice")} options={isoOptions} />, context.isos.length ? undefined : t("noIsos"))}
          {isWindows && field("virtioIso", <Choice value={draft.virtioIso} label={t("virtioIso")}
            onChange={virtioIso => update({ virtioIso })} empty={t("noIsoChoice")} options={isoOptions} />, t("virtioHelp"))}
          <div className="space-y-2">{check("onboot", "onboot")}{check("start", "start")}</div>
        </>}
        {step === 1 && <>
          <div className="grid gap-3 sm:grid-cols-2">
            {field("machine", <Choice value={draft.machine} label={t("machine")} onChange={value => update({ machine: value as Draft["machine"] })}
              options={[{ value: "q35", label: "q35" }, { value: "pc", label: "i440fx" }]} />)}
            {field("bios", <Choice value={draft.bios} label={t("bios")} onChange={value => update({ bios: value as Draft["bios"] })}
              options={[{ value: "seabios", label: "SeaBIOS" }, { value: "ovmf", label: "OVMF (UEFI)" }]} />)}
          </div>
          {field("cpuType", <Choice value={draft.cpu} label={t("cpuType")} onChange={cpu => update({ cpu })}
            options={CPU_TYPES.map(cpu => ({ value: cpu }))} />, t("cpuHelp"))}
          <div className="space-y-2">{check("tpm", "tpm")}{check("agent", "agent")}</div>
        </>}
        {step === 2 && <div className="grid gap-3 sm:grid-cols-2">
          {input("cores", "cores", number(1, context.limits.cores))}
          {input("memory", "memory", { ...number(64, context.limits.memory_mib), step: 64 })}
          {field("storage", <Choice value={draft.storage} label={t("storage")} onChange={value => update({ storage: value })}
            placeholder={t("selectStorage")} options={Object.entries(context.storages).map(([name, info]) => ({
              value: name, label: info.available_bytes ? `${name} · ${(info.available_bytes / 2 ** 30).toFixed(0)} GiB ${t("free")}` : name,
            }))} />)}
          {input("size", "size", number(1, 65536))}
          {field("bus", <Choice value={draft.bus} label={t("bus")} onChange={value => update({ bus: value as Draft["bus"] })}
            options={[{ value: "scsi", label: "SCSI (VirtIO SCSI)" }, { value: "virtio", label: "VirtIO Block" }, { value: "sata", label: "SATA" }]} />)}
          <div className="space-y-2 sm:pt-6">{check("discard", "discard")}{check("ssd", "ssd", draft.bus === "virtio")}</div>
        </div>}
        {step === 3 && <>
          {field("bridge", <Choice value={vlanInterface ? VLAN + vlanInterface : draft.bridge} onChange={value => {
            // A VLAN interface sets its bridge and tag; a bridge keeps no tag.
            const selected = value.startsWith(VLAN) ? context.vlans[value.slice(VLAN.length)] : undefined
            update(selected
              ? { bridge: selected.bridge, vlan: selected.tagged ? String(selected.vlan_id) : "", vlanInterface: value.slice(VLAN.length) }
              : { bridge: value, vlan: "", vlanInterface: "" })
          }} label={t("bridge")} empty={t("noNetwork")} options={[
            ...Object.entries(context.bridges).map(([bridge, info]) => ({ value: bridge, label: info.type === "vnet"
              ? [bridge, info.tag && `tag ${info.tag}`, info.zone ? `SDN ${info.zone}` : "SDN", info.alias].filter(Boolean).join(" · ")
              : bridge })),
            ...Object.entries(context.vlans).map(([name, vlan]) =>
              ({ value: VLAN + name, label: `${name} · VLAN ${vlan.vlan_id} · ${vlan.bridge}` })),
          ]} />)}
          {draft.bridge && <>
            {!vlanInterface && bridgeInfo?.vlan_supported && input("vlan", "vlan", { ...number(1, 4094), required: false })}
            {field("model", <Choice value={draft.model} label={t("model")} onChange={value => update({ model: value as Draft["model"] })}
              options={[{ value: "virtio", label: "VirtIO (paravirtualized)" }, { value: "e1000e", label: "Intel E1000E" }]} />)}
            {check("firewall", "firewall")}
          </>}
        </>}
        {step === 4 && <div className="space-y-2">
          {rows.map(([label, ...values], index) => <section key={label} className="rounded-md border p-2">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold">{label}</h3>
              <Button type="button" size="sm" variant="ghost" onClick={() => setStep(index)}>{t("edit")}</Button>
            </div>
            {values.filter(Boolean).map((value, valueIndex) =>
              <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]" key={valueIndex}>{value}</p>)}
          </section>)}
          {notes.map(note => <p key={note} role="note"
            className="flex items-start gap-2 rounded-md border border-blue-500/40 bg-blue-500/10 p-2 text-sm text-blue-700 dark:text-blue-300">
            <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />{t("note." + note)}
          </p>)}
        </div>}
      </fieldset>
      {errorMessage}
      <div className="flex flex-wrap justify-between gap-2 border-t pt-3">
        <DialogClose asChild><Button type="button" variant="outline">{t("cancel")}</Button></DialogClose>
        <div className="flex flex-wrap justify-end gap-2">
          {step > 0 && <Button type="button" variant="outline" disabled={busy}
            onClick={() => { setError(""); setStep(step - 1) }}><ArrowLeft className="mr-1 h-4 w-4" />{t("back")}</Button>}
          {step < 4
            ? <Button type="submit" className={primary} disabled={busy || (step === 2 && !Object.keys(context.storages).length)}>
              {t("next")}<ArrowRight className="ml-1 h-4 w-4" />
            </Button>
            : <Button type="submit" className={primary} disabled={busy}>
              {busy && <Loader2 className="mr-1.5 h-4 w-4 animate-spin" aria-hidden="true" />}{t("confirmCreate")}
            </Button>}
        </div>
      </div>
    </form>
  </>
}

type StepState = "pending" | "running" | "done" | "warned" | "failed"

// Each Proxmox task of the operation, and where it stands.
function stepStates(operation: Operation | null): { phase: string; state: StepState }[] {
  if (!operation) return [{ phase: "create", state: "running" }]
  const current = Math.max(0, operation.steps.indexOf(operation.phase))
  return operation.steps.map((phase, index) => {
    const finished: StepState = operation.warned.includes(phase) ? "warned" : "done"
    if (index < current) return { phase, state: finished }
    if (index > current) return { phase, state: "pending" }
    if (operation.status === "running") return { phase, state: "running" }
    return { phase, state: operation.status === "succeeded" ? finished : "failed" }
  })
}

function Progress({ operation, t }: { operation: Operation | null; t: (key: string) => string }) {
  const icon = (state: StepState) => ({
    pending: <Circle className="h-4 w-4 text-muted-foreground/50" />,
    running: <Loader2 className="h-4 w-4 animate-spin text-blue-500" />,
    done: <Check className="h-4 w-4 text-green-500" />,
    warned: <TriangleAlert className="h-4 w-4 text-amber-500" />,
    failed: <X className="h-4 w-4 text-destructive" />,
  })[state]
  return <ol className="space-y-1" aria-label={t("steps")}>
    {stepStates(operation).map(({ phase, state }) => {
      const log = operation?.log[phase]
      return <li key={phase} className="rounded-md px-2 py-1.5">
        <div className="flex items-center gap-3">
          <span className="flex h-5 w-5 shrink-0 items-center justify-center" aria-hidden="true">{icon(state)}</span>
          <span className={`min-w-0 flex-1 text-sm ${state === "pending" ? "text-muted-foreground" : state === "failed" ? "text-destructive" : ""}`}>
            {t("phase." + phase)}
          </span>
        </div>
        {log?.length ? <pre className="ml-8 mt-1 max-h-56 overflow-auto whitespace-pre-wrap break-all rounded-md border border-border bg-background p-2 font-mono text-[11px] leading-relaxed text-muted-foreground">
          {log.join("\n")}
        </pre> : null}
      </li>
    })}
  </ol>
}
