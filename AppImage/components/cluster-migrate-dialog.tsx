"use client"

// Moving a guest to another node of the cluster. Proxmox is asked first
// where the guest can go (its migration preconditions); the move itself is
// a Proxmox task the Cluster tab follows after this dialog closes.

import { useEffect, useState } from "react"
import { AlertTriangle, ArrowRight, HardDrive, Loader2, ShieldCheck } from "lucide-react"
import { fetchApi } from "../lib/api-config"
import { useT } from "../lib/i18n/provider"
import { cancelButtonClass, formatBytes } from "../lib/utils"
import type { ClusterGuest, MigrationAccepted, MigrationPrecheck, MigrationTarget } from "../lib/cluster"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog"
import { Button } from "./ui/button"
import { Checkbox } from "./ui/checkbox"
import { Label } from "./ui/label"
import { OptionSelect } from "./option-select"

// The kinds of refusal Proxmox names, with underscores (QEMU) or hyphens (LXC).
const REASON_KEYS: Record<string, string> = {
  unavailable_storages: "storage", "unavailable-storages": "storage",
  unavailable_resources: "resources", "unavailable-resources": "resources",
  "blocking-ha-resources": "ha", blocking_ha_resources: "ha",
}

export function ClusterMigrateDialog({ guest, onClose, onStarted }: {
  guest: ClusterGuest | null
  onClose: () => void
  onStarted: (guest: ClusterGuest, accepted: MigrationAccepted) => void
}) {
  const t = useT()
  const [check, setCheck] = useState<MigrationPrecheck | null>(null)
  const [loadError, setLoadError] = useState("")
  const [target, setTarget] = useState("")
  const [copyDisks, setCopyDisks] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState("")

  useEffect(() => {
    if (!guest) return
    let cancelled = false
    setCheck(null); setLoadError(""); setSubmitError(""); setTarget(""); setCopyDisks(true)
    fetchApi<MigrationPrecheck>(`/api/cluster/guests/${guest.vmid}/migrate`)
      .then(result => {
        if (cancelled) return
        setCheck(result)
        setTarget(result.targets.find(row => row.allowed)?.node || "")
      })
      .catch(error => { if (!cancelled) setLoadError(error instanceof Error ? error.message : String(error)) })
    return () => { cancelled = true }
  }, [guest])

  const name = guest ? guest.name || `${guest.type === "lxc" ? "CT" : "VM"} ${guest.vmid}` : ""
  const disks = (check?.local_disks || []).filter(disk => !disk.cdrom)
  const refused = (check?.targets || []).filter(row => !row.allowed)
  const allowed = (check?.targets || []).filter(row => row.allowed)

  const reason = (row: MigrationTarget) => row.reasons.map(({ kind, items }) => {
    const key = REASON_KEYS[kind]
    return key ? t(`cluster.migrate.reasons.${key}`, { items: items.join(", ") }) : `${kind}: ${items.join(", ")}`
  }).join(" · ") || t("cluster.migrate.reasons.other")

  const submit = async () => {
    if (!guest || !target) return
    setSubmitting(true); setSubmitError("")
    try {
      const accepted = await fetchApi<MigrationAccepted>(`/api/cluster/guests/${guest.vmid}/migrate`, {
        method: "POST",
        body: JSON.stringify({ target, with_local_disks: guest.type === "qemu" && disks.length > 0 && copyDisks }),
      })
      onStarted(guest, accepted)
      onClose()
    } catch (error) {
      setSubmitError(error instanceof Error ? error.message : String(error))
    } finally {
      setSubmitting(false)
    }
  }

  const mode = !check ? "" : check.live ? "live" : check.restart ? "restart" : "offline"

  return (
    <Dialog open={guest !== null} onOpenChange={open => { if (!open && !submitting) onClose() }}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{t("cluster.migrate.title", { name })}</DialogTitle>
          <DialogDescription>
            {guest && t("cluster.migrate.description", { vmid: guest.vmid, node: guest.node })}
          </DialogDescription>
        </DialogHeader>

        {!check && !loadError && (
          <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> {t("cluster.migrate.checking")}
          </p>
        )}
        {loadError && <p role="alert" className="text-sm text-red-500">{t("cluster.migrate.loadFailed", { error: loadError })}</p>}

        {check && (
          <div className="space-y-4 text-sm">
            {allowed.length === 0 ? (
              <p role="alert" className="text-amber-500">{t("cluster.migrate.noTargets")}</p>
            ) : (
              <div className="space-y-1.5">
                <p className="font-medium">{t("cluster.migrate.target")}</p>
                <div className="flex items-center gap-2">
                  <span className="font-mono text-muted-foreground">{check.node}</span>
                  <ArrowRight className="h-4 w-4 shrink-0 text-muted-foreground" />
                  <OptionSelect value={target} onChange={setTarget} className="flex-1"
                    ariaLabel={t("cluster.migrate.target")}
                    options={allowed.map(row => ({ value: row.node, label: row.node }))} />
                </div>
              </div>
            )}

            {refused.length > 0 && (
              <ul className="space-y-1 rounded-md border border-border p-2 text-xs text-muted-foreground">
                {refused.map(row => (
                  <li key={row.node}>
                    <span className="font-medium text-foreground">{t("cluster.migrate.refused", { node: row.node })}</span>
                    {" — "}{reason(row)}
                  </li>
                ))}
              </ul>
            )}

            {mode && <p className="rounded-md bg-blue-500/10 p-2 text-blue-600 dark:text-blue-300">{t(`cluster.migrate.mode.${mode}`)}</p>}

            {check.local_resources.length > 0 && check.running && (
              <p className="flex gap-2 text-amber-500">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                {t("cluster.migrate.localResources", { items: check.local_resources.join(", ") })}
              </p>
            )}

            {guest?.type === "qemu" && disks.length > 0 && (
              <div className="space-y-2 rounded-md border border-border p-2">
                <p className="flex items-center gap-2 font-medium">
                  <HardDrive className="h-4 w-4" /> {t("cluster.migrate.localDisks", { count: disks.length })}
                </p>
                <ul className="space-y-0.5 font-mono text-xs text-muted-foreground">
                  {disks.map(disk => (
                    <li key={disk.volid}>{disk.volid}{disk.size ? ` · ${formatBytes(disk.size)}` : ""}</li>
                  ))}
                </ul>
                <div className="flex items-center gap-2">
                  <Checkbox id="cluster-migrate-disks" checked={copyDisks} onCheckedChange={value => setCopyDisks(value === true)} />
                  <Label htmlFor="cluster-migrate-disks" className="font-normal">{t("cluster.migrate.copyDisks")}</Label>
                </div>
              </div>
            )}

            {guest?.ha && (
              <p className="flex gap-2 text-muted-foreground">
                <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-green-500" /> {t("cluster.migrate.haNote")}
              </p>
            )}
            {check.source === "members" && <p className="text-xs text-muted-foreground">{t("cluster.migrate.noPrecheck")}</p>}
            {submitError && <p role="alert" className="text-red-500">{submitError}</p>}
          </div>
        )}

        <DialogFooter>
          <Button variant="outline" className={cancelButtonClass} onClick={onClose} disabled={submitting}>
            {t("cluster.cancel")}
          </Button>
          <Button onClick={submit} disabled={!target || submitting} className="bg-blue-500 text-white hover:bg-blue-600">
            {submitting && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
            {t("cluster.migrate.submit")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
