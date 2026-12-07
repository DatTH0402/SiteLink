export interface User {
  id: number
  email: string
  username: string
  full_name?: string
  role: 'admin' | 'user'
  is_active: boolean
  auth_provider: 'local' | 'sso' | 'ldap'
}

export interface Site {
  id: number
  mien?: string
  tinh?: string
  phuong_xa?: string
  site_name_cu?: string
  site_name: string
  site_vip?: string
  lat: number
  long: number
  tram_2g: boolean
  tram_3g: boolean
  tram_4g: boolean
  tram_5g: boolean
  repeater: boolean
  booster: boolean
  node_truyen_dan_only: boolean
  tram_phu_song_tsca: boolean
  phan_loai_tram?: string
  moran_3g?: string
  moran_4g?: string
  moran_5g?: string
  ma_ptm?: string
  do_cao_dinh_cot_anten?: string   // changed: number → string
  do_cao_cot_anten?: string        // changed: number → string
  dia_chi?: string
  ghi_chu?: string
}

export interface CellBase {
  id: number
  site_id: number
  mien?: string
  tinh?: string
  phuong_xa?: string
  site_name: string
  site_name_old?: string
  cell_name: string
  cell_name_old?: string
  subcell_id?: string        // optional - tells apart cells sharing one cell_name
  cell_vip?: string
  moran?: string
  lat: number
  long: number
  vung_phu_song?: string
  vendor: string
  do_cao_anten?: string    // changed: number → string
  azimuth?: string         // changed: number → string
  m_tilt?: string          // changed: number → string
  e_tilt?: string          // changed: number → string
  total_tilt?: string      // changed: number → string
  loai_anten?: string
  baseband?: string
  rf?: string
  cell_id?: string
  mimo?: string
  bbu_name?: string
  cell_status?: string
  cell_max_power?: string
  dump_date?: string
  oss?: string
}

export interface Cell3G extends CellBase {
  chung_anten?: string
  arfcn?: string
  uarfcn?: string
  lac?: string
  rac?: string
  psc?: string
  ura_id?: string
  cpich_power?: string
  rnc_name?: string
}

export interface Cell4G extends CellBase {
  chung_anten?: string
  enodeb_id?: string
  earfcn?: string
  tac?: string
  pci?: string
  root_sequence_id?: string
  bandwidth?: string
  eci?: string
}

export interface Cell5G extends CellBase {
  chung_anten?: string
  gnodeb_id?: string
  tac?: string
  pci?: string
  root_sequence_id?: string
  ssb_arfcn?: string
  center_arfcn?: string
  gscn?: string
  bandwidth?: string
  nci?: string
  mu_mimo?: string
}

export interface ReportRow {
  mien?: string
  tinh?: string
  site_count: number
  site_2g: number
  site_3g: number
  site_4g: number
  site_5g: number
  cell_3g: number
  cell_4g: number
  cell_5g: number
}

export interface AuditLog {
  id: number
  username: string
  full_name: string
  email: string
  action: string
  table_name: string
  record_id: number
  old_value?: string
  new_value?: string
  timestamp: string
}

export interface TinhItem {
  ten_tinh: string
  mien: string
}

export interface PhuongXaItem {
  id: number
  mien: string
  ten_tinh: string
  ten_phuong_xa: string
  ma_tinh: string
  ma_phuong_xa: string
  ky_tu_1_6: string
}

export interface AntennaItem {
  id: number
  name: string
  band?: string
  no_of_ports?: number
  no_of_beam?: number
  horizontal_bw?: string
  vertical_bw?: string
  gain?: string
  etilt?: string
  h?: string
  w?: string
  d?: string
  weight?: string
  connector_type?: string
  ghi_chu?: string
  is_5g_aau?: boolean
}

export interface ProvinceChartItem {
  tinh: string
  site_count: number
}

export interface CellProvinceChartItem {
  tinh: string
  cell_count: number
}

export interface SiteDryRunResult {
  to_create: number
  to_update: number
  errors: number
  error_details: string[]
  preview_create: string[]
  preview_update: string[]
  dry_run: true
  has_fatal_errors?: boolean
}

export interface CellDryRunResult {
  to_create: number
  to_update: number
  sites_to_create: number
  errors: number
  error_details: string[]
  preview_create: string[]
  preview_update: string[]
  preview_new_sites: string[]
  dry_run: true
  has_fatal_errors?: boolean
}

export interface ImportResult {
  created: number
  updated: number
  sites_auto_created?: number
  errors: string[]
}

export interface AntennaFull {
  id: number
  name: string
  no_of_ports?: number
  band?: string
  no_of_beam?: number
  horizontal_bw?: string
  vertical_bw?: string
  gain?: string
  etilt?: string
  h?: string
  w?: string
  d?: string
  weight?: string
  connector_type?: string
  ghi_chu?: string
  is_5g_aau: boolean
  spec_file_name?: string
  spec_file_path?: string
}
