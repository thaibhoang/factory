// Vietnamese names of the causes of a request (`ESCALATION_CAUSES` and the others of `HumanRequest`).
const CAUSES: Record<string, string> = {
  needs_human: "Cần người quyết định",
  max_visits: "Một bước đã chạy quá số lần cho phép",
  rounds: "Quá số vòng sửa",
  denied: "Lượt chạy bị từ chối",
  overflow: "Ngữ cảnh quá lớn",
  no_handoff: "Không có bàn giao",
  after_agent: "Lỗi sau khi agent chạy xong",
  submit: "Bàn giao bị từ chối",
  merge: "Gộp nhánh thất bại",
  dead: "Công việc đã hỏng hẳn",
  approve_spec: "Duyệt đặc tả",
  feature_ready: "Tính năng đã sẵn sàng",
}

export function causeLabel(cause: string): string {
  return Object.hasOwn(CAUSES, cause) ? CAUSES[cause]! : cause
}

const FEATURE_STATES: Record<string, string> = {
  waiting: "Đang chờ bạn",
  running: "Đang chạy",
  queued: "Đang xếp hàng",
  finished: "Đã xong",
  stopped: "Đã dừng",
}

export function featureStateLabel(state: string): string {
  return Object.hasOwn(FEATURE_STATES, state) ? FEATURE_STATES[state]! : state
}

const REQUEST_STATES: Record<string, string> = {
  open: "Đang mở",
  answered: "Đã trả lời",
  approved: "Đã duyệt",
  dismissed: "Đã bỏ qua",
}

export function requestStateLabel(state: string): string {
  return Object.hasOwn(REQUEST_STATES, state) ? REQUEST_STATES[state]! : state
}
