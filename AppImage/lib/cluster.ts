import { fetchApi } from "./api-config"

// What /api/cluster/* answers (flask_cluster_routes.py).

export interface ClusterSummary {
  is_cluster: boolean
  name: string | null
  quorate: boolean | null
  nodes_total: number | null
  nodes_online: number | null
  local_node: string | null
}

export interface NodeHa {
  status: string | null
  lrm_mode: string | null
  lrm_state: string | null
  maintenance: boolean
  maintenance_requested: boolean
}

export interface ClusterNode {
  name: string
  status: string
  local: boolean
  ip: string | null
  nodeid: number | null
  cpu: number | null
  maxcpu: number | null
  mem: number | null
  maxmem: number | null
  disk: number | null
  maxdisk: number | null
  uptime: number | null
  guests: { total: number; running: number; vms: number; cts: number }
  ha: NodeHa | null
}

export interface GuestHa {
  sid: string
  requested: string
  state: string | null
  node: string | null
  group: string | null
}

export interface ClusterGuest {
  vmid: number
  name: string | null
  node: string
  type: "qemu" | "lxc"
  status: string
  cpu: number | null
  maxcpu: number | null
  mem: number | null
  maxmem: number | null
  disk: number | null
  maxdisk: number | null
  uptime: number | null
  tags: string[]
  template: boolean
  lock: string | null
  ha: GuestHa | null
}

export interface ClusterOverview {
  cluster: ClusterSummary
  nodes: ClusterNode[]
  guests: ClusterGuest[]
  truncated: boolean
  ha: { configured: boolean; error: string | null; master: string | null }
  observed_at: number
}

export interface MigrationTarget {
  node: string
  allowed: boolean
  reasons: { kind: string; items: string[] }[]
}

export interface MigrationPrecheck {
  vmid: number
  name: string | null
  node: string
  type: "qemu" | "lxc"
  running: boolean
  source: "proxmox" | "members"
  live: boolean
  restart: boolean
  local_disks: { volid: string; size: number | null; cdrom: boolean }[]
  local_resources: string[]
  targets: MigrationTarget[]
}

export interface MigrationAccepted { task: string; ha: boolean; node: string; target: string; vmid: number }

interface TaskStatus { status: "running" | "stopped"; exitstatus?: string | null; ok: boolean; log?: string[] }

// A migration failed in Proxmox: its exit status and the end of its log.
export class TaskFailed extends Error {
  constructor(public exitstatus: string, public log: string[]) {
    super(exitstatus)
  }
}

// A live migration of a large VM can take a long time: wait as long as the
// task runs, and give up only when its status cannot be read any more.
export async function waitForClusterTask(task: string): Promise<TaskStatus> {
  let readFailures = 0
  for (;;) {
    let result: TaskStatus
    try {
      result = await fetchApi<TaskStatus>(`/api/cluster/tasks/${encodeURIComponent(task)}`, {
        signal: AbortSignal.timeout(15_000),
      })
      readFailures = 0
    } catch {
      if (++readFailures >= 5) throw new Error("taskUnreadable")
      await new Promise(resolve => setTimeout(resolve, 3000))
      continue
    }
    if (result.status === "stopped") {
      if (result.ok) return result
      throw new TaskFailed(result.exitstatus || "", result.log || [])
    }
    await new Promise(resolve => setTimeout(resolve, 2000))
  }
}

// Use as a share of the whole, 0–100, or null when either side is unknown.
export function percent(used: number | null | undefined, total: number | null | undefined): number | null {
  if (used == null || !total) return null
  return Math.max(0, Math.min(100, (used / total) * 100))
}
