"use client"

// The defaults of Community Scripts on this host: the storages, root access
// and settings of the containers its scripts create. They are kept in the
// file Community Scripts reads itself, default.vars, and used when a script
// is run with "User Defaults"; the storages also by "Default", which then
// asks for none. Every field can be left to each script's own default.

import { useEffect, useState, type ReactNode } from "react"
import { HardDrive, KeyRound, Loader2, Network, Server, SlidersHorizontal } from "lucide-react"
import { fetchApi } from "../lib/api-config"
import { useT } from "../lib/i18n/provider"
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "./ui/dialog"
import { Button } from "./ui/button"
import { Input } from "./ui/input"
import { Textarea } from "./ui/textarea"
import { OptionSelect, type Option } from "./option-select"

interface Storage { name: string; type: string; active: boolean; available: number | null }

interface DefaultsState {
  path: string
  exists: boolean
  revision: string
  values: Record<string, string>
  password_set: boolean
  other_keys: string[]
  template_storages: Storage[]
  container_storages: Storage[]
  bridges: string[]
  timezones: string[]
}

// What happens to the root password on saving.
type PasswordMode = "keep" | "set" | "remove"

const ENDPOINT = "/api/catalog/cs-defaults"
const KNOWN_ERRORS = ["invalid_value", "storage_unavailable", "bridge_unavailable", "password_length",
  "password_characters", "changed_meanwhile", "file_unwritable", "file_unreadable"]

function formatBytes(bytes: number) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
  let value = bytes
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++ }
  return `${value.toFixed(value >= 100 || unit === 0 ? 0 : 1)} ${units[unit]}`
}

function Section({ icon, title, children }: { icon: ReactNode; title: string; children: ReactNode }) {
  return (
    <section className="grid gap-3">
      <h3 className="m-0 flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-muted-foreground">{icon}{title}</h3>
      <div className="grid gap-4 sm:grid-cols-2">{children}</div>
    </section>
  )
}

function Field({ id, label, hint, error, wide, children }: {
  id: string; label: string; hint?: string; error?: string; wide?: boolean; children: ReactNode
}) {
  return (
    <div className={`grid content-start gap-1.5 ${wide ? "sm:col-span-2" : ""}`}>
      <label htmlFor={id} className="text-sm font-medium">{label}</label>
      {children}
      {error ? <p id={`${id}-error`} role="alert" className="m-0 text-xs text-red-500">{error}</p>
        : hint ? <p className="m-0 text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  )
}

export function CsDefaultsDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const t = useT()
  const [state, setState] = useState<DefaultsState | null>(null)
  const [values, setValues] = useState<Record<string, string>>({})
  const [passwordMode, setPasswordMode] = useState<PasswordMode>("keep")
  const [password, setPassword] = useState("")
  const [loadError, setLoadError] = useState("")
  const [attempt, setAttempt] = useState(0)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<{ field?: string; code: string; message: string } | null>(null)

  useEffect(() => {
    if (!open) return
    let active = true
    setState(null)
    setLoadError("")
    setError(null)
    setSaved(false)
    setPasswordMode("keep")
    setPassword("")
    fetchApi<DefaultsState>(ENDPOINT)
      .then(data => { if (active) { setState(data); setValues(data.values) } })
      .catch(e => { if (active) setLoadError(e instanceof Error ? e.message : String(e)) })
    return () => { active = false }
  }, [open, attempt])

  const touched = (key: string) => {
    setSaved(false)
    setError(current => current?.field === key ? null : current)
  }
  const set = (key: string) => (value: string) => {
    setValues(v => ({ ...v, [key]: value }))
    touched(key)
  }

  const errorText = (code: string, message: string) =>
    KNOWN_ERRORS.includes(code) ? t(`catalog.csDefaults.errors.${code}`) : message
  const fieldError = (key: string) => error?.field === key ? errorText(error.code, error.message) : undefined

  async function save() {
    if (!state) return
    setSaving(true)
    setError(null)
    try {
      const body: Record<string, unknown> = { revision: state.revision, values }
      // An empty box keeps the password set: only "Remove" takes it out.
      if (passwordMode === "set" && password) body.password = password
      if (passwordMode === "remove") body.password = ""
      const data = await fetchApi<DefaultsState>(ENDPOINT, { method: "PUT", body: JSON.stringify(body) })
      setState(data)
      setValues(data.values)
      setPasswordMode("keep")
      setPassword("")
      setSaved(true)
    } catch (e) {
      const err = e as Error & { body?: { error?: string; field?: string } }
      setError({ field: err.body?.field, code: err.body?.error || "", message: err.message })
    } finally {
      setSaving(false)
    }
  }

  const scriptDefault: Option = { value: "", label: t("catalog.csDefaults.scriptDefault") }
  const yesNo: Option[] = [scriptDefault, { value: "yes", label: t("catalog.csDefaults.yes") }, { value: "no", label: t("catalog.csDefaults.no") }]
  const onOff: Option[] = [scriptDefault, { value: "1", label: t("catalog.csDefaults.yes") }, { value: "0", label: t("catalog.csDefaults.no") }]
  const storageOptions = (list: Storage[], current: string): Option[] => {
    const options: Option[] = [{ value: "", label: t("catalog.csDefaults.askEachTime") }]
    for (const s of list) {
      const free = s.available != null ? ` · ${t("catalog.csDefaults.free", { size: formatBytes(s.available) })}` : ""
      options.push({ value: s.name, label: `${s.name} (${s.type})${free}${s.active ? "" : ` · ${t("catalog.csDefaults.inactive")}`}` })
    }
    // A storage the file names that no longer holds this content is still shown.
    if (current && !list.some(s => s.name === current)) options.push({ value: current, label: `${current} · ${t("catalog.csDefaults.notAvailable")}` })
    return options
  }
  const bridgeOptions = (list: string[], current: string): Option[] => [
    scriptDefault,
    ...[...list, ...(current && !list.includes(current) ? [current] : [])].map(name => ({ value: name, label: name })),
  ]

  const select = (key: string, label: string, options: Option[], hint?: string) => (
    <Field id={`cs-${key}`} label={label} hint={hint} error={fieldError(key)}>
      <OptionSelect value={values[key] ?? ""} onChange={set(key)} options={options} ariaLabel={label} className="w-full" />
    </Field>
  )
  const input = (key: string, label: string, props: { hint?: string; placeholder?: string; numeric?: boolean; list?: string } = {}) => (
    <Field id={`cs-${key}`} label={label} hint={props.hint} error={fieldError(key)}>
      <Input id={`cs-${key}`} value={values[key] ?? ""} onChange={e => set(key)(e.target.value)}
        placeholder={props.placeholder ?? t("catalog.csDefaults.scriptDefault")} inputMode={props.numeric ? "numeric" : undefined}
        list={props.list} autoComplete="off" spellCheck={false}
        aria-invalid={!!fieldError(key)} aria-describedby={fieldError(key) ? `cs-${key}-error` : undefined} />
    </Field>
  )

  const passwordError = fieldError("var_pw")
  const passwordHint = passwordMode === "remove" ? t("catalog.csDefaults.passwordRemoved")
    : passwordMode === "keep" && state?.password_set ? t("catalog.csDefaults.passwordSet")
    : t("catalog.csDefaults.passwordHint")

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-3xl w-[calc(100vw-1.5rem)] p-0 gap-0 flex flex-col overflow-hidden max-h-[calc(100dvh-env(safe-area-inset-top)-env(safe-area-inset-bottom)-24px)]">
        <div className="px-5 sm:px-6 pt-5 pb-4 border-b border-border grid gap-1.5 pr-14">
          <DialogTitle className="text-lg font-semibold">{t("catalog.csDefaults.title")}</DialogTitle>
          <DialogDescription className="text-sm text-muted-foreground">{t("catalog.csDefaults.description")}</DialogDescription>
        </div>

        <div className="flex-1 overflow-y-auto px-5 sm:px-6 py-5">
          {!state && !loadError && (
            <div className="grid place-items-center py-16 text-muted-foreground"><Loader2 className="h-6 w-6 animate-spin" /></div>
          )}
          {loadError && (
            <div className="py-12 text-center text-muted-foreground space-y-3">
              <p>{loadError}</p>
              <Button variant="outline" size="sm" onClick={() => setAttempt(n => n + 1)}>{t("actions.retry")}</Button>
            </div>
          )}
          {state && (
            <form id="cs-defaults-form" className="grid gap-7" onSubmit={e => { e.preventDefault(); save() }}>
              <div className="rounded-lg border border-border border-l-4 border-l-cyan-500 bg-muted/30 px-3 py-2.5 text-sm">
                {t("catalog.csDefaults.howToUse")}
              </div>

              <Section icon={<HardDrive className="h-4 w-4" />} title={t("catalog.csDefaults.storage")}>
                {select("var_template_storage", t("catalog.csDefaults.templateStorage"),
                  storageOptions(state.template_storages, values.var_template_storage), t("catalog.csDefaults.templateStorageHint"))}
                {select("var_container_storage", t("catalog.csDefaults.containerStorage"),
                  storageOptions(state.container_storages, values.var_container_storage), t("catalog.csDefaults.containerStorageHint"))}
              </Section>

              <Section icon={<KeyRound className="h-4 w-4" />} title={t("catalog.csDefaults.access")}>
                <Field id="cs-var_pw" label={t("catalog.csDefaults.rootPassword")} error={passwordError} hint={passwordHint}>
                  {passwordMode === "set" || (passwordMode === "keep" && !state.password_set) ? (
                    <div className="flex gap-2">
                      <Input id="cs-var_pw" type="password" autoComplete="new-password" value={password}
                        onChange={e => { setPassword(e.target.value); setPasswordMode(e.target.value || state.password_set ? "set" : "keep"); touched("var_pw") }}
                        placeholder={t("catalog.csDefaults.passwordPlaceholder")}
                        aria-invalid={!!passwordError} aria-describedby={passwordError ? "cs-var_pw-error" : undefined} />
                      {state.password_set && (
                        <Button type="button" variant="outline" onClick={() => { setPasswordMode("keep"); setPassword(""); touched("var_pw") }}>
                          {t("catalog.csDefaults.cancel")}
                        </Button>
                      )}
                    </div>
                  ) : (
                    <div className="flex gap-2">
                      <Button type="button" variant="outline" size="sm" onClick={() => { setPasswordMode("set"); touched("var_pw") }}>
                        {t("catalog.csDefaults.change")}
                      </Button>
                      {passwordMode === "keep" ? (
                        <Button type="button" variant="outline" size="sm" onClick={() => { setPasswordMode("remove"); touched("var_pw") }}>
                          {t("catalog.csDefaults.remove")}
                        </Button>
                      ) : (
                        <Button type="button" variant="outline" size="sm" onClick={() => { setPasswordMode("keep"); touched("var_pw") }}>
                          {t("catalog.csDefaults.cancel")}
                        </Button>
                      )}
                    </div>
                  )}
                </Field>
                {select("var_ssh", t("catalog.csDefaults.ssh"), yesNo, t("catalog.csDefaults.sshHint"))}
                <Field id="cs-var_ssh_authorized_key" label={t("catalog.csDefaults.sshKey")} wide
                  hint={t("catalog.csDefaults.sshKeyHint")} error={fieldError("var_ssh_authorized_key")}>
                  <Textarea id="cs-var_ssh_authorized_key" value={values.var_ssh_authorized_key ?? ""} rows={3}
                    onChange={e => set("var_ssh_authorized_key")(e.target.value)} spellCheck={false}
                    placeholder="ssh-ed25519 AAAA… user@host" className="font-mono text-xs"
                    aria-invalid={!!fieldError("var_ssh_authorized_key")}
                    aria-describedby={fieldError("var_ssh_authorized_key") ? "cs-var_ssh_authorized_key-error" : undefined} />
                </Field>
              </Section>

              <Section icon={<Server className="h-4 w-4" />} title={t("catalog.csDefaults.resources")}>
                {input("var_cpu", t("catalog.csDefaults.cpu"), { numeric: true })}
                {input("var_ram", t("catalog.csDefaults.ram"), { numeric: true })}
                {input("var_disk", t("catalog.csDefaults.disk"), { numeric: true })}
                <p className="m-0 self-end text-xs text-muted-foreground">{t("catalog.csDefaults.resourcesHint")}</p>
              </Section>

              <Section icon={<Network className="h-4 w-4" />} title={t("catalog.csDefaults.network")}>
                {select("var_brg", t("catalog.csDefaults.bridge"), bridgeOptions(state.bridges, values.var_brg))}
                {input("var_vlan", t("catalog.csDefaults.vlan"), { numeric: true, placeholder: t("catalog.csDefaults.none") })}
                {input("var_mtu", t("catalog.csDefaults.mtu"), { numeric: true })}
                {select("var_ipv6_method", t("catalog.csDefaults.ipv6"), [scriptDefault,
                  { value: "auto", label: "SLAAC" }, { value: "dhcp", label: "DHCPv6" }, { value: "none", label: t("catalog.csDefaults.none") }])}
                {input("var_ns", t("catalog.csDefaults.dns"), { placeholder: t("catalog.csDefaults.fromHost") })}
                {input("var_searchdomain", t("catalog.csDefaults.searchDomain"), { placeholder: t("catalog.csDefaults.fromHost") })}
                {select("var_apt_cacher", t("catalog.csDefaults.aptCacher"), yesNo)}
                {input("var_apt_cacher_ip", t("catalog.csDefaults.aptCacherAddress"), { placeholder: "192.168.1.10:3142" })}
              </Section>

              <Section icon={<SlidersHorizontal className="h-4 w-4" />} title={t("catalog.csDefaults.container")}>
                {select("var_unprivileged", t("catalog.csDefaults.containerType"), [scriptDefault,
                  { value: "1", label: t("catalog.csDefaults.unprivileged") }, { value: "0", label: t("catalog.csDefaults.privileged") }])}
                {select("var_nesting", t("catalog.csDefaults.nesting"), onOff)}
                {select("var_keyctl", t("catalog.csDefaults.keyctl"), onOff)}
                {select("var_fuse", t("catalog.csDefaults.fuse"), yesNo)}
                {select("var_tun", t("catalog.csDefaults.tun"), yesNo)}
                {select("var_protection", t("catalog.csDefaults.protection"), yesNo)}
                {select("var_verbose", t("catalog.csDefaults.verbose"), yesNo)}
                {input("var_timezone", t("catalog.csDefaults.timezone"), { placeholder: t("catalog.csDefaults.fromHost"), list: "cs-timezones" })}
                {input("var_tags", t("catalog.csDefaults.tags"), { placeholder: "community-script", hint: t("catalog.csDefaults.tagsHint") })}
                <datalist id="cs-timezones">
                  <option value="host" />
                  {state.timezones.map(zone => <option key={zone} value={zone} />)}
                </datalist>
              </Section>

              <p className="m-0 text-xs text-muted-foreground break-words">
                {t("catalog.csDefaults.file", { path: state.path })}
                {state.other_keys.length > 0 && <> {t("catalog.csDefaults.otherKeys", { keys: state.other_keys.join(", ") })}</>}
              </p>
            </form>
          )}
        </div>

        {state && (
          <div className="flex flex-wrap items-center justify-end gap-3 border-t border-border px-5 sm:px-6 py-3">
            {error && (
              <span role="alert" className="mr-auto flex items-center gap-2 text-sm text-red-500">
                {error.field ? t("catalog.csDefaults.errors.checkFields") : errorText(error.code, error.message)}
                {error.code === "changed_meanwhile" && (
                  <Button type="button" variant="outline" size="sm" onClick={() => setAttempt(n => n + 1)}>{t("catalog.csDefaults.reload")}</Button>
                )}
              </span>
            )}
            {saved && !error && <span role="status" className="mr-auto text-sm text-green-500">{t("catalog.csDefaults.saved")}</span>}
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>{t("actions.close")}</Button>
            <Button type="submit" form="cs-defaults-form" disabled={saving} className="bg-green-600 hover:bg-green-700 text-white">
              {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}{t("catalog.csDefaults.save")}
            </Button>
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}
