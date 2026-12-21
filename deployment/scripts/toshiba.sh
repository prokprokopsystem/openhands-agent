#!/usr/bin/env bash
# Подготовка дополнительного USB-HDD Toshiba MK3265GSX на mini-server.
# Только для владельца mini-server. Без параметра записи на диск нет.
# --check выполняет диагностику, --prepare-RESERVE_320GB также уничтожает
# прежнюю разметку Toshiba. Оба режима могут установить пакеты через apt.
# Не переподключать устройства во время работы. Не запускать повторно после сбоя.
set -Eeuo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
LOG_FILE=""
TARGET_BY_WWN="/dev/disk/by-id/wwn-0x3001237923792379"
TARGET_BY_PATH="/dev/disk/by-path/pci-0000:00:14.0-usb-0:5:1.0-scsi-0:0:0:0"
TARGET_WWN="0x3001237923792379"
TARGET_MODEL="MK3265GSX"
TARGET_VENDOR="TOSHIBA"
TARGET_REV="1.02"
TARGET_SECTORS=625142448
TARGET_BYTES=320072933376
TARGET_LOGICAL_BLOCK=512
TARGET_USB_VID="0bda"
TARGET_USB_PID="9201"
USB_HASH="7316038b0948f1dd68d4afad71be9125b1080bb20b182c9968ae787cca289d55"
NEW_LABEL="RESERVE_320GB"

STAGE="подготовка"
DEV=""
DEV_NAME=""
USB_PORT=""
SCSI_ADDR=""
PART_DEV=""
PART_NAME=""
PART_UUID=""
PART_PARTUUID=""
PART_BYTES=""
FS_SIZE_BYTES=""
FS_AVAIL_BYTES=""
MOUNTED=0
MOUNT_POINT=""
WORK_TMP=""
BADBLOCKS_FILE=""
JOURNAL_FILE=""
SMART_OUT=""
SMART_RC=0
POWER_ON_HOURS=""
TEMP_C=""
REALLOCATED=""
PENDING=""
UNCORRECTABLE=""
REPORTED_UNCORRECT=""
CRC_ERRORS=""
CRC_BEFORE=""
KMSG_SINCE=""
DISKSEQ=""
PARTS=()
MOUNTPOINTS=""

log() {
  printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

step() {
  STAGE="$1"
  printf '\n========== %s ==========\n' "$1"
  log "$1"
}

die() {
  printf '\nОСТАНОВ [%s] этап «%s»: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$STAGE" "$*" >&2
  exit 1
}

cleanup() {
  local rc=$?
  trap - EXIT
  if [[ ${MOUNTED:-0} -eq 1 && -n ${MOUNT_POINT:-} ]]; then
    if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
      umount "$MOUNT_POINT" || printf 'ПРЕДУПРЕЖДЕНИЕ: не удалось размонтировать %s\n' "$MOUNT_POINT" >&2
    fi
  fi
  if [[ -n ${WORK_TMP:-} && -d ${WORK_TMP:-} ]]; then
    if [[ -n ${MOUNT_POINT:-} ]] && mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
      printf 'ПРЕДУПРЕЖДЕНИЕ: точка %s ещё смонтирована; временный каталог %s не удалён\n' "$MOUNT_POINT" "$WORK_TMP" >&2
    else
      rm -f -- "$WORK_TMP/reserve-test.bin" && rmdir -- "$MOUNT_POINT" "$WORK_TMP" || die "временный каталог оставлен"
    fi
  fi
  printf '\nЖУРНАЛ: %s\n' "${LOG_FILE:-?}"
  exit "$rc"
}

read_sys_attr() {
  local path="$1" value
  [[ -r $path ]] || die "не читается $path"
  value="$(tr -d ' \r\n' < "$path" 2>&1)" || die "ошибка чтения $path: $value"
  [[ -n $value ]] || die "пустое значение в $path"
  printf '%s' "$value"
}

prop_value() {
  local key="$1" text="$2"
  awk -F= -v k="$key" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' <<< "$text"
}

export_value() {
  local key="$1"
  awk -F= -v k="$key" '$1 == k { sub(/^[^=]*=/, ""); print; exit }'
}

get_smart_attr() {
  local id="$1" name="$2" val
  val="$(awk -v id="$id" -v name="$name" '($1 "") == id && $2 == name { print $10; exit }' <<< "$SMART_OUT")"
  [[ -n $val ]] || return 1
  val="${val%%[!0-9]*}"
  [[ $val =~ ^[0-9]+$ ]] || return 1
  printf '%s' "$val"
}

verify_partition_on_disk() {
  local part="$1" pn link parent
  [[ -n $part ]] || die "не задан путь раздела"
  pn="${part##*/}"
  [[ $part =~ ^/dev/sdd[123]$ ]] || die "неожиданное имя раздела: '$pn'"
  [[ -b $part ]] || die "раздел $part не является блочным устройством"
  [[ -d /sys/class/block/$pn ]] || die "в sysfs нет сведений о разделе $pn"
  link="$(readlink -f -- "/sys/class/block/$pn" 2>&1)" || die "не удалось прочитать ссылку sysfs для $pn: $link"
  [[ -n $link && -e $link ]] || die "ссылка sysfs для $pn не существует: '$link'"
  parent="$(basename "$(dirname "$link")")"
  [[ $parent == "$DEV_NAME" ]] || die "раздел $part не принадлежит проверенному диску $DEV (родитель в sysfs: '$parent')"
}

load_partitions() {
  local out rc line name type rest saw_disk=0
  [[ -n $DEV ]] || die "внутренняя ошибка: DEV не задан"
  set +e
  out="$(lsblk -nrpo NAME,TYPE "$DEV" 2>&1)"
  rc=$?
  set -e
  (( rc == 0 )) || die "lsblk не смог прочитать разделы $DEV (код $rc): $out"
  PARTS=()
  while IFS= read -r line; do
    [[ -n $line ]] || continue
    read -r name type rest <<< "$line"
    [[ -n $name && -n $type ]] || die "некорректная строка lsblk: '$line'"
    [[ $name == /dev/* ]] || die "lsblk вернул неожиданное имя устройства: '$name'"
    [[ -b $name ]] || die "устройство из lsblk не является блочным: $name"
    if [[ $name == "$DEV" && $type == disk ]]; then
      saw_disk=1
      continue
    fi
    [[ $type == part ]] || die "неожиданный тип устройства $name: '$type'"
    verify_partition_on_disk "$name"
    PARTS+=("$name")
  done <<< "$out"
  (( saw_disk == 1 )) || die "lsblk не вернул сведений о целом диске $DEV"
}

get_mountpoints() {
  local out rc line cleaned=""
  set +e
  out="$(lsblk -nrpo MOUNTPOINT "$DEV" 2>&1)"
  rc=$?
  set -e
  (( rc == 0 )) || die "lsblk не смог прочитать точки монтирования $DEV (код $rc): $out"
  while IFS= read -r line; do
    [[ $line =~ ^[[:space:]]*$ ]] && continue
    cleaned+="${line}"$'\n'
  done <<< "$out"
  MOUNTPOINTS="$cleaned"
}

assert_no_fstab_target() {
  local pattern="$1" file=/etc/fstab active rc matched
  [[ -r $file ]] || die "$file не читается; проверить отсутствие автоматического монтирования невозможно"
  set +e
  active="$(grep -vE '^[[:space:]]*(#|$)' "$file" 2>&1)"
  rc=$?
  set -e
  if (( rc > 1 )); then
    die "ошибка чтения $file (код $rc): $active"
  fi
  [[ -n $active ]] || return 0
  set +e
  matched="$(grep -E -- "$pattern" <<< "$active" 2>&1)"
  rc=$?
  set -e
  if (( rc > 1 )); then
    die "ошибка поиска в $file (код $rc): $matched"
  fi
  if (( rc == 0 )); then
    die "в $file есть ссылка на целевой диск/разделы: $matched"
  fi
}

install_tools() {
  step "Установка недостающих диагностических утилит"
  local pkgs=() c pkg_list
  command -v smartctl >/dev/null 2>&1 || pkgs+=(smartmontools)
  command -v sgdisk >/dev/null 2>&1 || pkgs+=(gdisk)
  command -v partprobe >/dev/null 2>&1 || pkgs+=(parted)
  for c in mkfs.ext4 e2fsck badblocks; do
    if ! command -v "$c" >/dev/null 2>&1; then pkgs+=(e2fsprogs); break; fi
  done
  for c in wipefs lsblk findmnt blkid blockdev mount umount mountpoint; do
    if ! command -v "$c" >/dev/null 2>&1; then pkgs+=(util-linux); break; fi
  done
  for c in cp rm mkdir mktemp sync sha256sum dd df; do
    if ! command -v "$c" >/dev/null 2>&1; then pkgs+=(coreutils); break; fi
  done
  command -v find >/dev/null 2>&1 || pkgs+=(findutils)
  command -v udevadm >/dev/null 2>&1 || pkgs+=(udev)
  command -v fuser >/dev/null 2>&1 || pkgs+=(psmisc)

  if ((${#pkgs[@]} > 0)); then
    pkg_list="$(printf '%s\n' "${pkgs[@]}" | sort -u)" || die "не удалось сформировать список пакетов"
    mapfile -t pkgs <<< "$pkg_list"
    log "Не хватает утилит; устанавливаются пакеты: ${pkgs[*]}"
    command -v apt-get >/dev/null 2>&1 || die "не найден apt-get"
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${pkgs[@]}"
  else
    log "Все необходимые утилиты уже установлены"
  fi

  local required=(smartctl sgdisk wipefs mkfs.ext4 e2fsck badblocks partprobe lsblk findmnt blkid blockdev udevadm mount umount mountpoint sync sha256sum dd df cp rm mkdir mktemp find awk sed grep tr journalctl tee sort fuser readlink)
  for c in "${required[@]}"; do
    command -v "$c" >/dev/null 2>&1 || die "после установки отсутствует команда $c"
  done
  log "ПРОЙДЕНО: необходимые утилиты доступны"
}

verify_identity() {
  step "Строгая идентификация Toshiba MK3265GSX"
  local -a candidates=(/dev/disk/by-id/usb-TOSHIBA_MK3265GSX_*-0:0)
  (( ${#candidates[@]} == 1 )) || die "неоднозначный USB by-id"
  local TARGET_BY_USB="${candidates[0]}"
  local link dev dev_name model vendor rev sectors lbs bytes type_raw type rc
  for link in "$TARGET_BY_WWN" "$TARGET_BY_USB" "$TARGET_BY_PATH"; do
    [[ -e $link ]] || die "не найдена ожидаемая постоянная ссылка $link"
    [[ -L $link ]] || die "$link не является символической ссылкой"
  done
  dev="$(readlink -f -- "$TARGET_BY_WWN" 2>&1)" || die "не удалось прочитать ссылку $TARGET_BY_WWN: $dev"
  [[ -n $dev && -b $dev ]] || die "ссылка $TARGET_BY_WWN не ведёт на блочное устройство: '$dev'"
  [[ $dev == /dev/sdd ]] || die "изменился состав устройств, нужен новый осмотр"
  dev_name="${dev##*/}"
  [[ $dev_name =~ ^sd[a-z]+$ ]] || die "неожиданное имя блочного устройства: $dev"
  if [[ -n $DEV && $dev != "$DEV" ]]; then
    die "блочное устройство изменилось: было $DEV, стало $dev — диск отключён, переподключён или подменён"
  fi
  if [[ -n $DEV_NAME && $dev_name != "$DEV_NAME" ]]; then
    die "имя блочного устройства изменилось: было $DEV_NAME, стало $dev_name"
  fi

  local ref
  ref="$(readlink -f -- "$TARGET_BY_USB" 2>&1)" || die "не удалось прочитать ссылку $TARGET_BY_USB: $ref"
  [[ $ref == "$dev" ]] || die "$TARGET_BY_USB указывает на $ref, а не на $dev"
  ref="$(readlink -f -- "$TARGET_BY_PATH" 2>&1)" || die "не удалось прочитать ссылку $TARGET_BY_PATH: $ref"
  [[ $ref == "$dev" ]] || die "$TARGET_BY_PATH указывает на $ref, а не на $dev"

  set +e
  type_raw="$(lsblk -dn -o TYPE "$dev" 2>&1)"
  rc=$?
  set -e
  (( rc == 0 )) || die "lsblk не смог определить тип $dev (код $rc): $type_raw"
  type="$(tr -d '[:space:]' <<< "$type_raw")"
  [[ $type == "disk" ]] || die "$dev не является целым диском (тип: '${type:-?}')"

  model="$(read_sys_attr "/sys/class/block/$dev_name/device/model")"
  vendor="$(read_sys_attr "/sys/class/block/$dev_name/device/vendor")"
  rev="$(read_sys_attr "/sys/class/block/$dev_name/device/rev")"
  sectors="$(read_sys_attr "/sys/class/block/$dev_name/size")"
  lbs="$(read_sys_attr "/sys/class/block/$dev_name/queue/logical_block_size")"
  [[ $model == "$TARGET_MODEL" ]] || die "модель '$model', ожидалась '$TARGET_MODEL'"
  [[ $vendor == "$TARGET_VENDOR" ]] || die "производитель '$vendor', ожидался '$TARGET_VENDOR'"
  [[ $rev == "$TARGET_REV" ]] || die "ревизия '$rev', ожидалась '$TARGET_REV'"
  [[ $sectors == "$TARGET_SECTORS" ]] || die "число секторов $sectors, ожидалось $TARGET_SECTORS"
  [[ $lbs == "$TARGET_LOGICAL_BLOCK" ]] || die "логический блок $lbs, ожидался $TARGET_LOGICAL_BLOCK"
  set +e
  bytes="$(blockdev --getsize64 "$dev" 2>&1)"
  rc=$?
  set -e
  (( rc == 0 )) || die "blockdev не смог прочитать размер $dev (код $rc): $bytes"
  [[ $bytes == "$TARGET_BYTES" ]] || die "ёмкость в байтах '$bytes', ожидалось $TARGET_BYTES"

  local udev_out udev_rc id_wwn id_vid id_pid id_serial id_model id_vendor devpath
  set +e
  udev_out="$(udevadm info --query=property --name="$dev" 2>&1)"
  udev_rc=$?
  set -e
  (( udev_rc == 0 )) || die "udevadm info не смог прочитать свойства $dev (код $udev_rc): $udev_out"
  id_wwn="$(prop_value ID_WWN "$udev_out")"
  id_vid="$(prop_value ID_USB_VENDOR_ID "$udev_out")"
  id_pid="$(prop_value ID_USB_MODEL_ID "$udev_out")"
  id_serial="$(prop_value ID_USB_SERIAL_SHORT "$udev_out")"
  id_model="$(prop_value ID_MODEL "$udev_out")"
  id_vendor="$(prop_value ID_VENDOR "$udev_out")"
  devpath="$(prop_value DEVPATH "$udev_out")"
  [[ $id_wwn == "$TARGET_WWN" ]] || die "udev ID_WWN '$id_wwn', ожидалось '$TARGET_WWN'"
  [[ $id_vid == "$TARGET_USB_VID" ]] || die "udev USB VID '$id_vid', ожидалось '$TARGET_USB_VID'"
  [[ $id_pid == "$TARGET_USB_PID" ]] || die "udev USB PID '$id_pid', ожидалось '$TARGET_USB_PID'"
  [[ $id_serial =~ ^[0-9]+$ && $TARGET_BY_USB == "/dev/disk/by-id/usb-TOSHIBA_MK3265GSX_${id_serial}-0:0" ]] || die "USB by-id"
  [[ $(printf %s "$id_serial" | sha256sum) == "$USB_HASH  -" ]] || die "USB serial"
  [[ $id_model == "$TARGET_MODEL" ]] || die "udev ID_MODEL '$id_model', ожидалось '$TARGET_MODEL'"
  [[ $id_vendor == "$TARGET_VENDOR" ]] || die "udev ID_VENDOR '$id_vendor', ожидалось '$TARGET_VENDOR'"
  [[ -n $devpath ]] || die "udev не сообщил DEVPATH"

  local usb_port scsi_addr
  usb_port="$(sed -n 's|.*/usb[0-9][0-9]*/\([0-9][0-9.-]*\)/.*|\1|p' <<< "$devpath" | head -n 1)"
  [[ -n $usb_port ]] || die "не удалось определить USB-порт из DEVPATH='$devpath'"
  scsi_addr="$(basename "$(readlink -f "/sys/class/block/$dev_name/device" 2>&1)")"
  [[ $scsi_addr =~ ^[0-9]+:[0-9]+:[0-9]+:[0-9]+$ ]] || die "не удалось определить SCSI-адрес: '$scsi_addr'"

  local diskseq="" diskseq_file="/sys/class/block/$dev_name/diskseq"
  if [[ -e $diskseq_file ]]; then
    [[ -r $diskseq_file ]] || die "не читается $diskseq_file"
    set +e
    diskseq="$(tr -d ' \r\n' < "$diskseq_file" 2>&1)"
    rc=$?
    set -e
    (( rc == 0 )) || die "ошибка чтения diskseq (код $rc): $diskseq"
  fi
    [[ -n $diskseq || ! -e $diskseq_file ]] || die "пустой diskseq"
  if [[ -z $diskseq ]]; then
    diskseq="$(prop_value DISKSEQ "$udev_out")"
  fi
  if [[ -n $diskseq ]]; then
    [[ $diskseq =~ ^[0-9]+$ ]] || die "некорректный diskseq: '$diskseq'"
    [[ $diskseq != 0 ]] || die "diskseq=0"
    if [[ -z $DISKSEQ ]]; then
      DISKSEQ="$diskseq"
      log "Зафиксирован diskseq=$DISKSEQ"
    elif [[ $diskseq != "$DISKSEQ" ]]; then
      die "diskseq изменился: был $DISKSEQ, стал $diskseq — диск отключён, переподключён или подменён"
    fi
  else
    die "нет diskseq, форматирование запрещено"
  fi

  if [[ -n $DEV && ( $USB_PORT != "$usb_port" || $SCSI_ADDR != "$scsi_addr" ) ]]; then
    die "изменились USB-порт/SCSI-адрес: было ${USB_PORT}/${SCSI_ADDR}, стало ${usb_port}/${scsi_addr}"
  fi
  DEV="$dev"
  DEV_NAME="$dev_name"
  USB_PORT="$usb_port"
  SCSI_ADDR="$scsi_addr"
  log "ПРОЙДЕНО: /dev/${DEV_NAME} = TOSHIBA ${TARGET_MODEL}, ${TARGET_SECTORS} секторов по ${TARGET_LOGICAL_BLOCK} Б (${TARGET_BYTES} Б), WWN ${TARGET_WWN}"
  log "USB-мост Realtek: VID=${TARGET_USB_VID} PID=${TARGET_USB_PID}, USB-серийный номер совпал; USB-порт ${USB_PORT}, SCSI ${SCSI_ADDR}"
}

verify_unused() {
  step "Проверка отсутствия использования диска"
  local p pn n holders rc hdir
  get_mountpoints
  [[ -z $MOUNTPOINTS ]] || die "диск или его раздел уже смонтированы: $MOUNTPOINTS"
  [[ -r /proc/mounts ]] || die "/proc/mounts не читается; проверить отсутствие монтирования невозможно"
  set +e
  grep -qE "^${DEV}([0-9]+)?[[:space:]]" /proc/mounts
  rc=$?
  set -e
  (( rc <= 1 )) || die "ошибка чтения /proc/mounts (код $rc)"
  if (( rc == 0 )); then die "в /proc/mounts есть запись для ${DEV}"; fi

  load_partitions
  local -a names=("$DEV_NAME")
  for p in "${PARTS[@]}"; do
    pn="${p##*/}"
    verify_partition_on_disk "$p"
    names+=("$pn")
  done
  [[ -r /proc/swaps ]] || die "/proc/swaps не читается; проверить использование swap невозможно"
  for n in "${names[@]}"; do
    hdir="/sys/class/block/$n/holders"
    [[ -d $hdir ]] || die "нет каталога holders для $n; проверить LVM/RAID невозможно"
    set +e
    holders="$(find "$hdir" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>&1)"
    rc=$?
    set -e
    (( rc == 0 )) || die "ошибка чтения holders $n (код $rc): $holders"
    [[ -z $holders ]] || die "у $n есть holders (LVM/RAID или другое использование): $holders"
    set +e
    grep -Eq "(^|[[:space:]]|/)$n([[:space:]]|$)" /proc/swaps
    rc=$?
    set -e
    (( rc <= 1 )) || die "ошибка чтения /proc/swaps (код $rc)"
    if (( rc == 0 )); then die "$n используется как swap"; fi
  done

  local pattern="RESERVE_320GB|$TARGET_WWN|usb-TOSHIBA_MK3265GSX_|pci-0000:00:14\\.0-usb-0:5:1\\.0-scsi-0:0:0:0|9e66f141|CCE84CA5E84C901E|2CF60845F60811AE|CEF24F65F24F50BF|/dev/${DEV_NAME}([0-9]+)?([^A-Za-z0-9]|$)"
  assert_no_fstab_target "$pattern"

  command -v fuser >/dev/null 2>&1 || die "не найдена команда fuser; проверить открытые процессы невозможно"
  local -a targets=("$DEV")
  for p in "${PARTS[@]}"; do targets+=("$p"); done
  local ferr
  set +e
  ferr="$(fuser "${targets[@]}" 2>&1)"
  rc=$?
  set -e
  if (( rc == 0 )); then
    die "устройство открыто процессом (fuser)"
  elif (( rc != 1 )) || [[ -n $ferr ]]; then
    die "fuser завершился с кодом $rc; проверить открытые процессы невозможно"
  fi
  log "ПРОЙДЕНО: не смонтирован, holders/LVM/RAID/swap/fstab/fuser отсутствуют"
}

run_smart() {
  local when="$1"
  set +e
  SMART_OUT="$(smartctl -a -d sat "$DEV" 2>&1)"
  SMART_RC=$?
  set -e
  printf '\n--- SMART (%s): smartctl -a -d sat %s; код %s ---\n%s\n--- конец SMART ---\n' "$when" "$DEV" "$SMART_RC" "$SMART_OUT"
}

validate_smart() {
  local when="$1" health val
  # Биты 0-5 — ошибка команды/открытия/чтения SMART или превышение порога. Биты 6-7 — старые журналы.
  if (( SMART_RC & 0x3F )); then
    die "smartctl ($when) вернул код $SMART_RC: ошибка/дефект SMART. Полный вывод в журнале."
  fi
  if (( SMART_RC & 0xC0 )); then
    log "Примечание: smartctl ($when) вернул биты старых журналов ошибок/самотестов (код $SMART_RC); см. полный вывод"
  fi
  if grep -qiE 'SMART support is:[[:space:]]*(Unavailable|Disabled)|Device does not support SMART|Unknown USB bridge|Read Device Identity failed|Identify failed|CHECK POWER MODE returned' <<< "$SMART_OUT"; then
    die "SMART через -d sat недоступен или вернул ошибку идентификации; режим usbjmicron не используется"
  fi
  if ! grep -qiE 'SMART support is:[[:space:]]*Available' <<< "$SMART_OUT"; then
    die "в выводе SMART нет строки 'SMART support is: Available'"
  fi
  if ! grep -qiE 'SMART support is:[[:space:]]*Enabled' <<< "$SMART_OUT"; then
    die "SMART не включён (Disabled); включать без отдельного решения владельца нельзя"
  fi
  health="$(awk -F: '/SMART overall-health self-assessment test result/ { v=$2; gsub(/^[ \t]+|[ \t]+$/, "", v); print v; exit }' <<< "$SMART_OUT")"
  [[ ${health^^} == "PASSED" ]] || die "SMART overall-health: '${health:-нет строки}', нужен PASSED"

  if ! val="$(get_smart_attr 9 Power_On_Hours)"; then die "SMART: отсутствует атрибут 9 Power_On_Hours"; fi
  POWER_ON_HOURS="$val"
  if val="$(get_smart_attr 194 Temperature_Celsius)"; then
    TEMP_C="$val"
  elif val="$(get_smart_attr 190 Airflow_Temperature_Cel)"; then
    TEMP_C="$val"
  else
    die "SMART: отсутствует атрибут температуры (194/190)"
  fi

  if ! val="$(get_smart_attr 5 Reallocated_Sector_Ct)"; then die "SMART: отсутствует атрибут 5 Reallocated_Sector_Ct"; fi
  REALLOCATED="$val"
  (( REALLOCATED == 0 )) || die "SMART: Reallocated_Sector_Ct=$REALLOCATED — переназначенные сектора; форматирование запрещено"

  if ! val="$(get_smart_attr 197 Current_Pending_Sector)"; then die "SMART: отсутствует атрибут 197 Current_Pending_Sector"; fi
  PENDING="$val"
  (( PENDING == 0 )) || die "SMART: Current_Pending_Sector=$PENDING — нестабильные сектора; форматирование запрещено"

  if ! val="$(get_smart_attr 198 Offline_Uncorrectable)"; then die "SMART: отсутствует атрибут 198 Offline_Uncorrectable"; fi
  UNCORRECTABLE="$val"
  (( UNCORRECTABLE == 0 )) || die "SMART: Offline_Uncorrectable=$UNCORRECTABLE — неисправимые сектора; форматирование запрещено"

  if val="$(get_smart_attr 187 Reported_Uncorrect)"; then
    REPORTED_UNCORRECT="$val"
    (( val == 0 )) || die "SMART: Reported_Uncorrect=$val — зафиксированы неисправимые ошибки; форматирование запрещено"
  else
    REPORTED_UNCORRECT="не сообщается"
  fi

  if val="$(get_smart_attr 199 UDMA_CRC_Error_Count)"; then
    CRC_ERRORS="$val"
  else
    CRC_ERRORS="не сообщается"
  fi

  log "SMART ($when) ПРОЙДЕНО: health=$health, Power_On_Hours=$POWER_ON_HOURS, Temp=${TEMP_C}°C, Reallocated=$REALLOCATED, Pending=$PENDING, Uncorrectable=$UNCORRECTABLE, Reported_Uncorrect=$REPORTED_UNCORRECT, UDMA_CRC=$CRC_ERRORS"
}

counter() {
  local v
  v="$(cat -- "$1")" || die "ioerr_cnt read failed"
  if [[ $v =~ ^0[xX]([0-9A-Fa-f]{1,8})$ ]]; then
    printf '%u' "$((16#${BASH_REMATCH[1]}))"
  elif [[ $v =~ ^[0-9]{1,10}$ ]]; then
    printf '%u' "$((10#$v))"
  else
    die "invalid ioerr_cnt"
  fi
}

old_layout() {
  local i p uuid
  local -a expected=(CCE84CA5E84C901E 2CF60845F60811AE CEF24F65F24F50BF)
  load_partitions
  (( ${#PARTS[@]} == 3 )) || die "требуются три исходных раздела"
  [[ $(blkid -p -s PTTYPE -o value "$DEV") == dos ]] || die "ожидалась MBR"
  for i in 0 1 2; do
    p="$DEV$((i+1))"
    verify_partition_on_disk "$p"
    [[ $(blkid -p -s TYPE -o value "$p") == ntfs ]] || die "$p не NTFS"
    uuid="$(blkid -p -s UUID -o value "$p")" || die "UUID $p"
    [[ $uuid == "${expected[i]}" ]] || die "чужой раздел $p"
  done
}

surface_scan() {
  step "Полная проверка поверхности чтением и контроль ошибок USB"
  local scan_since start_ts end_ts scan_rc ioerr_before ioerr_after ioerr_path rc
  local journal_text journal_rc hits pattern
  ioerr_path="/sys/class/block/$DEV_NAME/device/ioerr_cnt"
  [[ -r $ioerr_path ]] || die "не читается $ioerr_path; проверить ошибки ввода-вывода невозможно"
  ioerr_before="$(counter "$ioerr_path")" || die "ioerr_cnt"
  [[ $ioerr_before =~ ^[0-9]+$ ]] || die "некорректный ioerr_cnt: '$ioerr_before'"

  BADBLOCKS_FILE="$(mktemp "${LOG_FILE}.badblocks.XXXXXX")" || die "не удалось безопасно создать файл журнала badblocks"
  chmod 0600 "$BADBLOCKS_FILE"
  JOURNAL_FILE="$(mktemp "${LOG_FILE}.journal.XXXXXX")" || die "не удалось безопасно создать файл журнала ядра"
  chmod 0600 "$JOURNAL_FILE"

  scan_since="${KMSG_SINCE:-$(date '+%Y-%m-%d %H:%M:%S')}"
  start_ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  log "Старт badblocks (только чтение, без записи): $start_ts; лог блоков: $BADBLOCKS_FILE"
  set +e
  badblocks -sv -b 512 -o "$BADBLOCKS_FILE" "$DEV"
  scan_rc=$?
  set -e
  end_ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  log "badblocks завершён: код $scan_rc; старт $start_ts; конец $end_ts"
  if (( scan_rc != 0 )); then
    die "badblocks вернул код $scan_rc (ошибка чтения или найдены дефекты); список: $BADBLOCKS_FILE"
  fi
  [[ -f $BADBLOCKS_FILE && ! -L $BADBLOCKS_FILE ]] || die "нет отчёта badblocks"
  if [[ -s $BADBLOCKS_FILE ]]; then
    log "Первые строки списка дефектных блоков:"
    sed -n '1,20p' "$BADBLOCKS_FILE"
    die "полная проверка поверхности нашла дефекты; форматирование запрещено"
  fi

  set +e
  journal_text="$(journalctl -k --since "$scan_since" --no-pager 2>&1)"
  journal_rc=$?
  set -e
  printf '%s\n' "$journal_text" > "$JOURNAL_FILE"
  chmod 0600 "$JOURNAL_FILE"
  if (( journal_rc != 0 )); then
    die "journalctl -k вернул код $journal_rc: невозможно проверить ошибки USB/ядра"
  fi
  pattern="(usb ${USB_PORT}:|scsi ${SCSI_ADDR}|sd ${SCSI_ADDR}|\\[${DEV_NAME}\\]|dev ${DEV_NAME}([^A-Za-z0-9]|$))"
  set +e
  hits="$(printf '%s\n' "$journal_text" | grep -iE "$pattern")"
  rc=$?
  set -e
  (( rc <= 1 )) || die "ошибка поиска сообщений USB/диска в журнале ядра (код $rc)"
  if [[ -n $hits ]]; then
    local jerr
    jerr="$(mktemp "${JOURNAL_FILE}.errors.XXXXXX")" || die "не удалось безопасно создать файл ошибок журнала ядра"
    printf '%s\n' "$hits" > "$jerr"
    chmod 0600 "$jerr"
    log "Сообщения ядра по целевому диску/USB во время проверки:"
    printf '%s\n' "$hits"
    die "обнаружены сообщения ядра по USB/диску во время проверки поверхности; форматирование запрещено"
  fi
  log "ПРОЙДЕНО: в журнале ядра с $scan_since нет сообщений USB/SCSI/I/O по целевому диску"

  ioerr_after="$(counter "$ioerr_path")" || die "ioerr_cnt"
  [[ $ioerr_after =~ ^[0-9]+$ ]] || die "некорректный ioerr_cnt после проверки: '$ioerr_after'"
  log "SCSI ioerr_cnt: до=$ioerr_before, после=$ioerr_after"
  if (( ioerr_after != ioerr_before )); then
    die "SCSI ioerr_cnt вырос с $ioerr_before до $ioerr_after — ошибки ввода-вывода"
  fi

  verify_identity

  step "Повторный SMART после проверки поверхности"
  run_smart "после проверки поверхности"
  validate_smart "после проверки поверхности"
  if [[ $CRC_ERRORS =~ ^[0-9]+$ && $CRC_BEFORE =~ ^[0-9]+$ ]]; then
    if (( CRC_ERRORS > CRC_BEFORE )); then
      die "UDMA_CRC_Error_Count вырос с $CRC_BEFORE до $CRC_ERRORS — проблемы USB/питания/кабеля"
    fi
    log "UDMA_CRC_Error_Count: до=$CRC_BEFORE, после=$CRC_ERRORS (роста нет)"
  fi
  log "ПРОЙДЕНО: поверхность прочитана полностью без дефектов; журнал USB/ядра чист; SMART после проверки PASSED"
}

format_disk() {
  step "Повторная идентификация и проверка перед очисткой"
  verify_identity
  verify_unused
  load_partitions
  old_layout
  log "Старые разделы перед очисткой: ${PARTS[*]:-нет}"
  local wipe_out wipe_rc p
  log "Текущие сигнатуры (wipefs --no-act):"
  set +e
  wipe_out="$(wipefs --no-act "$DEV" 2>&1)"
  wipe_rc=$?
  set -e
  (( wipe_rc == 0 )) || die "wipefs --no-act $DEV завершился кодом $wipe_rc: $wipe_out"
  printf '%s\n' "$wipe_out"
  for p in "${PARTS[@]}"; do
    set +e
    wipe_out="$(wipefs --no-act "$p" 2>&1)"
    wipe_rc=$?
    set -e
    (( wipe_rc == 0 )) || die "wipefs --no-act $p завершился кодом $wipe_rc: $wipe_out"
    printf '%s\n' "$wipe_out"
  done

  old_layout
  step "Удаление старой разметки и сигнатур Windows"
  for p in "${PARTS[@]}"; do
    verify_identity
    verify_partition_on_disk "$p"
    verify_unused
    verify_identity
    wipefs -a "$p" || die "сбой wipefs"
  done
  verify_identity
  verify_unused
  verify_identity
  wipefs -a "$DEV" || die "сбой wipefs"

  verify_identity
  verify_unused
  verify_identity
  sgdisk --zap-all "$DEV" || die "сбой sgdisk"

  verify_identity
  verify_unused
  step "Создание таблицы GPT и одного раздела на весь объём"
  verify_identity
  sgdisk -o -n 1:0:0 -t 1:8300 -c 1:"$NEW_LABEL" "$DEV" || die "сбой sgdisk"
  partprobe "$DEV" || die "сбой partprobe"
  udevadm settle --timeout=60 || die "сбой udevadm"

  local found="" i
  for i in {1..30}; do
    verify_identity
    load_partitions
    if ((${#PARTS[@]} == 1)); then
      found="${PARTS[0]}"
      break
    fi
    sleep 1
  done
  [[ -n $found ]] || die "после разметки не найден ровно один раздел (найдено: ${#PARTS[@]})"
  PART_DEV="$found"
  PART_NAME="${found##*/}"
  verify_identity
  verify_partition_on_disk "$PART_DEV"
  verify_unused

  local bytes_rc
  set +e
  PART_BYTES="$(blockdev --getsize64 "$PART_DEV" 2>&1)"
  bytes_rc=$?
  set -e
  (( bytes_rc == 0 )) || die "blockdev не смог прочитать размер $PART_DEV (код $bytes_rc): $PART_BYTES"
  if [[ ! $PART_BYTES =~ ^[0-9]+$ ]] || (( PART_BYTES <= 300000000000 || PART_BYTES >= TARGET_BYTES )); then
    die "неожиданный размер нового раздела: '$PART_BYTES' байт"
  fi
  log "Новый раздел: $PART_DEV, $PART_BYTES байт"

  step "Форматирование EXT4 с меткой $NEW_LABEL"
  verify_identity
  verify_partition_on_disk "$PART_DEV"
  verify_unused
  verify_identity
  [[ ${#PARTS[@]} == 1 && ${PARTS[0]} == /dev/sdd1 && $PART_DEV == /dev/sdd1 ]] || die "ожидался один раздел"
  [[ $(blkid -p -s PTTYPE -o value "$DEV") == gpt ]] || die "нет GPT"
  verify_partition_on_disk "$PART_DEV"
  mkfs.ext4 -L "$NEW_LABEL" "$PART_DEV" || die "сбой mkfs.ext4"
  sync || die "сбой sync"

  local blkid_out blkid_rc fs_type fs_label fs_uuid partuuid_raw partuuid_rc
  set +e
  blkid_out="$(blkid -p -o export "$PART_DEV" 2>&1)"
  blkid_rc=$?
  set -e
  (( blkid_rc == 0 )) || die "blkid не смог прочитать ФС $PART_DEV (код $blkid_rc): $blkid_out"
  printf '\nblkid -p -o export %s:\n%s\n' "$PART_DEV" "$blkid_out"
  fs_type="$(export_value TYPE <<< "$blkid_out")"
  fs_label="$(export_value LABEL <<< "$blkid_out")"
  fs_uuid="$(export_value UUID <<< "$blkid_out")"
  [[ $fs_type == "ext4" ]] || die "после mkfs тип ФС '$fs_type', ожидался ext4"
  [[ $fs_label == "$NEW_LABEL" ]] || die "метка '$fs_label', ожидалась '$NEW_LABEL'"
  [[ -n $fs_uuid ]] || die "не удалось прочитать UUID раздела"
  PART_UUID="$fs_uuid"
  set +e
  partuuid_raw="$(lsblk -no PARTUUID "$PART_DEV" 2>&1)"
  partuuid_rc=$?
  set -e
  (( partuuid_rc == 0 )) || die "lsblk не смог прочитать PARTUUID $PART_DEV (код $partuuid_rc): $partuuid_raw"
  PART_PARTUUID="$(tr -d '[:space:]' <<< "$partuuid_raw")"
  [[ -n $PART_PARTUUID ]] || die "не удалось прочитать PARTUUID раздела"
  log "Форматирование ПРОЙДЕНО: TYPE=$fs_type LABEL=$fs_label UUID=$PART_UUID PARTUUID=$PART_PARTUUID размер=$PART_BYTES байт"
  lsblk -o NAME,SIZE,FSTYPE,LABEL,UUID,PARTUUID,MOUNTPOINT "$DEV"
}

control_check() {
  step "Контрольная запись, чтение и проверка файловой системы"
  verify_identity
  verify_partition_on_disk "$PART_DEV"
  WORK_TMP="$(mktemp -d /var/tmp/hdd-reserve-check.XXXXXX)"
  MOUNT_POINT="$WORK_TMP/mnt"
  mkdir -p "$MOUNT_POINT"
  local src="$WORK_TMP/reserve-test.bin" src_sha w_sha r_sha entries
  dd if=/dev/urandom of="$src" bs=1M count=32 status=none
  src_sha="$(sha256sum "$src" | awk '{print $1}')"
  [[ $src_sha =~ ^[0-9a-f]{64}$ ]] || die "не удалось вычислить SHA-256 тестового файла"
  log "Тестовый файл: 32 МиБ, SHA-256 $src_sha"

  verify_identity
  verify_partition_on_disk "$PART_DEV"
  [[ $(blkid -p -s UUID -o value "$PART_DEV") == "$PART_UUID" ]] || die "UUID перед mount"
  mount -t ext4 -o rw,noatime "$PART_DEV" "$MOUNT_POINT" || die "сбой mount"
  MOUNTED=1
  cp -- "$src" "$MOUNT_POINT/reserve-test.bin"
  sync || die "сбой sync"
  w_sha="$(sha256sum "$MOUNT_POINT/reserve-test.bin" | awk '{print $1}')"
  [[ $w_sha == "$src_sha" ]] || die "SHA-256 записанного файла не совпал с исходным"
  FS_SIZE_BYTES="$(df -B1 --output=size "$MOUNT_POINT" | awk 'NR==2 {print $1}')"
  FS_AVAIL_BYTES="$(df -B1 --output=avail "$MOUNT_POINT" | awk 'NR==2 {print $1}')"
  [[ $FS_SIZE_BYTES =~ ^[0-9]+$ && $FS_AVAIL_BYTES =~ ^[0-9]+$ ]] || die "не удалось получить размер и доступное место из df"
  log "Запись на смонтированный раздел: SHA-256 совпал; размер ФС=$FS_SIZE_BYTES Б, доступно=$FS_AVAIL_BYTES Б"
  umount "$MOUNT_POINT" || die "сбой umount"
  MOUNTED=0

  # Читаем тестовый файл заново с диска через отдельное read-only монтирование.
  verify_identity
  verify_partition_on_disk "$PART_DEV"
  [[ $(blkid -p -s UUID -o value "$PART_DEV") == "$PART_UUID" ]] || die "UUID перед mount"
  mount -t ext4 -o ro,noload "$PART_DEV" "$MOUNT_POINT" || die "сбой mount"
  MOUNTED=1
  r_sha="$(sha256sum "$MOUNT_POINT/reserve-test.bin" | awk '{print $1}')"
  [[ $r_sha == "$src_sha" ]] || die "SHA-256 при чтении с диска не совпал с исходным"
  log "Чтение с диска (ro,noload): SHA-256 совпал"
  umount "$MOUNT_POINT" || die "сбой umount"
  MOUNTED=0

  verify_identity
  verify_partition_on_disk "$PART_DEV"
  [[ $(blkid -p -s UUID -o value "$PART_DEV") == "$PART_UUID" ]] || die "UUID перед mount"
  mount -t ext4 -o rw,noatime "$PART_DEV" "$MOUNT_POINT" || die "сбой mount"
  MOUNTED=1
  rm -f -- "$MOUNT_POINT/reserve-test.bin"
  sync || die "сбой sync"
  [[ ! -e "$MOUNT_POINT/reserve-test.bin" ]] || die "тестовый файл не удалён"
  umount "$MOUNT_POINT" || die "сбой umount"
  MOUNTED=0
  sync || die "сбой sync"
  log "Тестовый файл удалён, раздел размонтирован"

  local fsck_rc
  set +e
  e2fsck -fn "$PART_DEV"
  fsck_rc=$?
  set -e
  log "e2fsck -fn: код $fsck_rc"
  (( fsck_rc == 0 )) || die "e2fsck -fn обнаружил проблемы или вернул ошибку (код $fsck_rc)"

  verify_identity
  verify_partition_on_disk "$PART_DEV"
  [[ $(blkid -p -s UUID -o value "$PART_DEV") == "$PART_UUID" ]] || die "UUID перед mount"
  mount -t ext4 -o ro,noload "$PART_DEV" "$MOUNT_POINT" || die "сбой mount"
  MOUNTED=1
  entries="$(find "$MOUNT_POINT" -mindepth 1 -maxdepth 1 ! -name lost+found -printf '%f\n')"
  umount "$MOUNT_POINT" || die "сбой umount"
  MOUNTED=0
  [[ -z $entries ]] || die "на разделе остались файлы: $entries"
  log "ПРОЙДЕНО: тестовый файл отсутствует; на разделе только lost+found; ФС проверена"

  rm -f -- "$WORK_TMP/reserve-test.bin" && rmdir -- "$MOUNT_POINT" "$WORK_TMP" || die "временный каталог оставлен"
  WORK_TMP=""
  MOUNT_POINT=""
}

final_checks() {
  step "Конечная проверка состояния"
  get_mountpoints
  [[ -z $MOUNTPOINTS ]] || die "диск всё ещё смонтирован: $MOUNTPOINTS"
  [[ -r /proc/mounts ]] || die "/proc/mounts не читается"
  local rc systemd_hits
  set +e
  grep -qE "^${PART_DEV}[[:space:]]|^${DEV}[[:space:]]" /proc/mounts
  rc=$?
  set -e
  (( rc <= 1 )) || die "ошибка чтения /proc/mounts (код $rc)"
  if (( rc == 0 )); then die "в /proc/mounts осталась запись для $DEV/$PART_DEV"; fi

  assert_no_fstab_target "RESERVE_320GB|$PART_UUID|$PART_PARTUUID"

  [[ -d /etc/systemd/system ]] || die "/etc/systemd/system не найден; проверить автоподключение невозможно"
  set +e
  systemd_hits="$(grep -RIlE -- "$PART_UUID|$PART_PARTUUID|RESERVE_320GB" /etc/systemd/system 2>&1)"
  rc=$?
  set -e
  (( rc <= 1 )) || die "ошибка поиска в /etc/systemd/system (код $rc): $systemd_hits"
  if (( rc == 0 )); then die "в /etc/systemd/system найдена ссылка на подготовленный раздел: $systemd_hits"; fi
  log "ПРОЙДЕНО: диск пуст (только lost+found), размонтирован, в fstab и systemd не прописан"
}

print_summary() {
  printf '\n================ ИТОГ ================\n'
  printf 'Дата завершения (UTC): %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf 'Устройство: %s (TOSHIBA %s), by-id %s, diskseq %s\n' "$DEV" "$TARGET_MODEL" "$TARGET_BY_WWN" "${DISKSEQ:-не сообщается}"
  printf 'Ёмкость диска: %s байт (%s секторов по %s Б)\n' "$TARGET_BYTES" "$TARGET_SECTORS" "$TARGET_LOGICAL_BLOCK"
  printf 'USB-мост: Realtek RTL9201 VID=%s PID=%s; USB-порт %s; SCSI %s\n' "$TARGET_USB_VID" "$TARGET_USB_PID" "$USB_PORT" "$SCSI_ADDR"
  printf 'SMART: Power_On_Hours=%s, Temp=%s°C, Reallocated=%s, Pending=%s, Uncorrectable=%s, Reported_Uncorrect=%s, UDMA_CRC=%s\n' "$POWER_ON_HOURS" "$TEMP_C" "$REALLOCATED" "$PENDING" "$UNCORRECTABLE" "$REPORTED_UNCORRECT" "$CRC_ERRORS"
  printf 'Проверка поверхности: badblocks чтением завершён без дефектов\n'
  printf 'Раздел: %s, размер %s байт, ФС ext4, метка %s\n' "$PART_DEV" "$PART_BYTES" "$NEW_LABEL"
  printf 'UUID: %s; PARTUUID: %s\n' "$PART_UUID" "$PART_PARTUUID"
  printf 'Доступно по df: %s байт (размер ФС %s байт)\n' "${FS_AVAIL_BYTES:-?}" "${FS_SIZE_BYTES:-?}"
  printf 'Монтирование: не смонтирован; fstab/systemd не изменялись; автоподключение не настроено\n'
  printf 'Журнал: %s\n' "$LOG_FILE"
  printf 'Статус: ГОТОВО (код 0)\n'
}

run_main() {
  trap cleanup EXIT
  trap 'rc=$?; if (( rc != 0 )) && [[ $- == *e* ]]; then printf "\nОСТАНОВ [%s] этап «%s»: неожиданная ошибка, код %s, строка %s\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$STAGE" "$rc" "$LINENO" >&2; fi' ERR

  printf '========== Подготовка HDD Toshiba MK3265GSX ==========\n'
  printf 'Начало (UTC): %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf 'Скрипт: %s\n' "$0"
  printf 'Журнал: %s\n' "$LOG_FILE"
  printf 'Режим: sudo/root, uid=%s\n' "$EUID"
  KMSG_SINCE="$(date '+%Y-%m-%d %H:%M:%S')"

  install_tools
  verify_identity
  verify_unused

  old_layout
  step "SMART (только -d sat, без usbjmicron)"
  run_smart "первичный"
  validate_smart "первичный"
  CRC_BEFORE="$CRC_ERRORS"
  log "Базовое значение UDMA_CRC_Error_Count: $CRC_BEFORE"

  surface_scan
  if [[ $MODE == --check ]]; then
    log "Диагностика завершена. Разметка не изменена."
    return 0
  fi
  format_disk
  control_check
  final_checks
  print_summary
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  [[ $# == 1 && ( $1 == --check || $1 == --prepare-RESERVE_320GB ) ]] || die "укажите --check или --prepare-RESERVE_320GB (стирает Toshiba)"
  readonly MODE="$1"
  (( EUID == 0 )) || die "требуется sudo"
  cd / || die "cd"
  exec 9>/run/toshiba-reserve-320.lock
  flock -n 9 || die "другой экземпляр уже работает"
  logdir="$(mktemp -d /var/log/toshiba-reserve.XXXXXXXX)"
  LOG_FILE="$logdir/prepare.log"
  printf 'Журнал: %s\n' "$LOG_FILE"
  set +e
  ( set -Eeuo pipefail; run_main ) 2>&1 | tee "$LOG_FILE"
  status=("${PIPESTATUS[@]}")
  (( status[0] == 0 && status[1] == 0 )) || exit 1
fi
