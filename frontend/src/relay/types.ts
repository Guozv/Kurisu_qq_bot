export type Fields = Record<string, string>
export type Counts = Record<string, number>
export type Source = {
  gid: string
  rev: number
  text_rev?: number
  redact_text?: boolean
  enabled: boolean
  models: boolean
  images: boolean
  report?: string
}
export type Rule = {
  id: string
  name: string
  rev: number
  enabled: boolean
  lane: string
  art_intake_only?: boolean
  art_portraits?: boolean
  art_albums?: boolean
  sources: string[]
  targets: string[]
  model: string
  outbound_model?: string
  intake_threshold?: number
  threshold: number
  standard: string
  delay: number
  hourly: number
  start: string
  end: string
  repeats: number
  max_auto_age_hours?: number
  kinds: string[]
  include: string[]
  exclude: string[]
  keywords: string[]
  blocked: string[]
  domains: string[]
  image_ocr: boolean
  gpt_images: boolean
  context_enabled?: boolean
  preferences_enabled?: boolean
}
export type Feedback = {
  id: string
  signal: string
  corrected_category?: string
  category?: string
  note?: string
  at?: number
  updated_at?: number
  manual_score?: number | null
}
export type Reaction = {
  is_reaction?: boolean
  reaction_check?: 'standalone' | 'confirmed' | 'disputed' | 'unavailable' | ''
}
export type Assessment = Reaction & {
  model?: string
  category?: string
  primary_category?: string
  tags?: string[]
  last_error?: string
  origin?: string
  score?: number | null
  reason?: string
  error?: string
  status?: string
  description?: string
  legacy?: boolean
  confidence?: number
  share_score?: number
  humor_score?: number
  art_score?: number
  quality_score?: number
  context_required?: boolean
  context_reason?: string
  prompt_version?: string
  model_version?: string
  cached_from?: string
  preference_used?: boolean
  views?: number
  at?: number
  recommend?: boolean | null
  samples?: {
    input_level?: number
    preflight?: boolean
    max_side?: number
    positions?: number[]
    total: number
    views?: { position: number; kind: string; count: number }[]
  }
}
export type ReviewInfo = {
  display_category?: '屎' | '涩图' | ''
  review_status?: 'pending' | 'skipped' | ''
  review_reason?: string
}
export type Task = ReviewInfo & {
  id: string
  stage: string
  status: string
  skip_reason?: string
  error?: string
  attempts: number
  next_attempt_at?: number
  last_error_code?: string
  lease_until?: number
  paused?: boolean | number
  excluded?: number
}
export type QueueJob = Task & {
  item_id: string
  gid: string
  model: string
  rule_id: string
  priority_tier: number
  source_kind: string
  manual_boost: number
  retry_scheduled: boolean
  review_only: boolean
  near_deadline?: boolean
  auto_deadline?: number
  expires_at?: number
  updated_at: number
  batch_limit?: number
}
type Message = { speaker: string; text: string }
export type Material = ReviewInfo & {
  compression?: {
    index: number
    before: number
    after: number
    original_size: number[]
    size: number[]
    frames: number
    format: string
  }[]
  id: string
  gid: string
  name?: string
  at: number
  kind: string
  art_album?: boolean
  delivery_mode?: 'images_only' | 'original'
  historical?: boolean
  incomplete?: boolean
  archived?: boolean
  archive_reason?: string
  correction?: 'fun' | 'art' | 'reaction' | ''
  reaction_corrected?: boolean
  review_only?: boolean
  excluded?: boolean
  manual_score?: number | null
  feedback?: Feedback[]
  nodes: (Message & { images: string[] })[]
  context_required?: boolean
  context?: { before: Message[]; after: Message[] }
  intake?: Assessment
  outbound?: Assessment
  review?: Assessment
  divergence?: number
  queue?: Task
  deliveries?: { target: string; status: string }[]
}
export type Candidate = ReviewInfo & {
  id: string
  item_id: string
  item: Material
  rule_name: string
  rule_id: string
  rule_rev: number
  rule_enabled: boolean
  candidate_version: number
  targets: string[]
  target_names: Fields
  target_statuses: Fields
  status: string
  intake_score: number | null
  intake_art_score?: number | null
  intake_category?: string
  intake_model: string
  intake_reason: string
  skip_reason: string
  context_reason?: string
  delivery_job_id: string
}
export type Page<T> = { items: T[]; total: number; reviewed?: number }
export type PickRow = ReviewInfo & {
  context_required?: boolean
  is_portrait?: boolean
  id: string
  ids: string[]
  lane: string
  items: Material[]
  category?: string
  rule: string
  rule_id?: string
  at: number
  status: string
  reason: string
  score?: number
}
export type Catchup = {
  rule_id: string
  rule_rev: number
  target: string
  count: number
  threshold: number
  estimated_minutes: number
  hourly: number
  interval_seconds: number
  skipped: Counts
}
export type Decision = {
  status: string
  model: string
  rule_id: string
  rule: string
  lane: string
  gid: string
  at: number
  reason: string
  code: string
  count: number
  score?: number
  threshold?: number
}
type Selection = { items: Material[]; reason?: string; category?: string }
type Result = {
  wins: number
  ms: number
  p95: number
  calls: number
  tokens?: number
  errors: number
  daily: number
}
type Blind = {
  model: string
  running: boolean
  total: number
  voted: number
  ready: number
  history_source?: string
  retry_at?: number
  report: string
  pool?: Counts
  current?: { id: string; items: Material[]; images_omitted: boolean; a: Selection; b: Selection }
  results?: {
    both: number
    neither: number
    same: number
    qwen: Result
    gpt: Result
    examples: { id: string; vote: string; qwen: Selection; gpt: Selection }[]
  }
}
type Pair = {
  item_id: string
  qwen_cat: string
  gpt_cat: string
  diff: number
  qwen_reason: string
  gpt_reason: string
  qwen_score: number
  gpt_score: number
}
type Worker = { state: string; model: string; paused: boolean; last_error?: string }
export type Queue = {
  items: QueueJob[]
  counts: Counts
  metrics: Counts
  qwen: { since?: number; until?: number; recovered_at?: number; error?: string }
  workers: {
    intake: Worker & {
      elapsed_seconds: number
      current_batch_images: number
      current_batch_items: number
      rate_per_min: number
      eta_seconds?: number
      live_waiting: number
      retry_waiting: number
      history_waiting: number
    }
    outbound: Worker & {
      waiting: number
      avg_seconds: number
      hourly_used: number
      hourly_limit: number
      daily_used: number
      daily_limit: number
      recover_at?: number
    }
    history_paused: boolean
  }
  alerts: { code: string; level: string; message: string }[]
  by_source: {
    gid: string
    new_items: number
    pending_intake: number
    pending_outbound: number
    pending_delivery: number
    failed: number
    live_waiting: number
    retry_waiting: number
    history_waiting: number
  }[]
}
export type RelayData = {
  compression?: { enabled: boolean; target_kib: number; max_edge: number; rev: number }
  groups: { id: string; name: string; joined: boolean; allowed: boolean }[]
  rules: Rule[]
  sources: Source[]
  categories: Record<string, string[]>
  stats: Counts
  jobs: { action: string; status: string; message: string; at: number }[]
  deliveries: {
    id: string
    gid: string
    target: string
    at: number
    count: number
    error: string
    status: string
  }[]
  picks: PickRow[]
  decisions: Decision[]
  blind: Blind
  probe: { available: boolean; vision: boolean; detail: string }
  catchup: Record<
    string,
    {
      batch_id: string
      active: boolean
      cancellable: boolean
      rule_name: string
      target: string
      sent_count: number
      queued_total: number
      skipped_count: number
      last_message: string
    }
  >
  v2: {
    enabled: boolean
    paused: boolean
    config_version: number
    intake_model: string
    source_intake_models: Fields
    default_outbound_model: string
    gpt_reasoning_effort: string
    use_preferences: boolean
    intake_batch_size: number
    intake_preview_limit: number
    outbound_preview_limit: number
    gpt_daily_limit: number
    gpt_hourly_limit: number
    max_auto_age_hours: number
  }
  queue: Queue
  funnel: {
    job_counts: Counts
    intake_completed: number
    outbound_completed: number
    intake_passed: number
    intake_pass_rate: number
    pending_outbound: number
    pending_manual: number
    review_only: number
    skip_reasons: { reason: string; count: number }[]
    origins: { stage: string; origin: string; items: number; cached: number }[]
  }
  quota: {
    day: string
    gpt: Counts
    qwen: Counts
    total_cache_hits: number
    pending_outbound: number
    by_origin: {
      origin: string
      model: string
      requests: number
      failures: number
      hits: number
      input_tokens: number
      output_tokens: number
    }[]
  }
  preferences: {
    totals: Counts
    total: number
    intake_mae?: number
    outbound_mae?: number
    with_category: number
    with_intake_score: number
    by_category: {
      category: string
      positive: number
      negative: number
      like_rate?: number
      manual_avg?: number
    }[]
    recent: Feedback[]
  }
  compare: {
    paired_count: number
    qwen_avg?: number
    gpt_avg?: number
    qwen_agreement?: number
    gpt_agreement?: number
    diff_bins: Counts
    qwen_high_gpt_low: Pair[]
    gpt_high_qwen_low: Pair[]
  }
}
