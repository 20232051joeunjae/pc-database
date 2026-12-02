import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

DB_CANDIDATES = {
    "cpu": [
        "pc_compatibility_database_v1_4_geekbench6_multicore.json",
        "pc_compatibility_database_with_geekbench6.json",
        "pc_compatibility_database_v1_1_2.json",
        "pc_compatibility_database_v1_1(2).json",
        "pc_compatibility_database_v1_1.json",
    ],
    "gpu": [
        "gpu_compatibility_database_with_timespy.json",
        "gpu_compatibility_database.json",
    ],
    "chipset": [
        "chipset_compatibility_database.json",
        "chipset_compatibility_database (1).json",
    ],
}

POWERSHELL_QUERY = r'''
$ErrorActionPreference = 'Stop'
$result = [ordered]@{
    cpu = @(Get-CimInstance Win32_Processor | Select-Object -First 1 Name, NumberOfCores, NumberOfLogicalProcessors, MaxClockSpeed)
    gpu = @(Get-CimInstance Win32_VideoController | Select-Object Name, AdapterRAM, DriverVersion, PNPDeviceID)
    motherboard = @(Get-CimInstance Win32_BaseBoard | Select-Object -First 1 Manufacturer, Product, Version)
    ram = @(Get-CimInstance Win32_PhysicalMemory | Select-Object Capacity, Speed, SMBIOSMemoryType, PartNumber, Manufacturer)
    bios = @(Get-CimInstance Win32_BIOS | Select-Object -First 1 SMBIOSBIOSVersion, ReleaseDate)
    ram_array = @(Get-CimInstance Win32_PhysicalMemoryArray | Select-Object -First 1 MaxCapacity, MaxCapacityEx, MemoryDevices)
}
$json = ConvertTo-Json -InputObject $result -Depth 6 -Compress
[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
'''


def load_database(kind):
    if kind not in DB_CANDIDATES:
        raise ValueError(f"알 수 없는 데이터베이스 종류입니다: {kind}")

    search_directories = []
    for directory in (BASE_DIR, Path.cwd()):
        if directory not in search_directories:
            search_directories.append(directory)

    for directory in search_directories:
        for filename in DB_CANDIDATES[kind]:
            path = directory / filename
            if path.exists():
                with path.open("r", encoding="utf-8-sig") as file:
                    data = json.load(file)
                required_key = {
                    "cpu": "cpu_catalog",
                    "gpu": "gpu_catalog",
                    "chipset": "chipset_catalog",
                }[kind]
                if not isinstance(data.get(required_key), list):
                    raise ValueError(f"{filename} 파일에 {required_key} 목록이 없거나 형식이 잘못되었습니다.")
                return data

    names = " 또는 ".join(DB_CANDIDATES[kind])
    raise FileNotFoundError(f"{kind} 데이터베이스 파일을 찾지 못했습니다. 필요한 파일: {names}")


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def clean_cpu_name(value):
    """Windows가 돌려주는 CPU 이름의 (R), (TM) 표기를 제거한다.

    예) '14th Gen Intel(R) Core(TM) i7-14700'
        -> '14th Gen Intel Core i7-14700'
    이 표기가 남아 있으면 normalize() 후 'coretmi714700'이 되어
    DB의 'Core i7-14700'('corei714700')과 일치하지 않는다.
    """
    text = str(value or "")
    text = re.sub(r"\((?:R|TM|C)\)", "", text, flags=re.I)
    text = re.sub(r"[®™©]", "", text)
    return text


def as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def run_windows_detection():
    if os.name != "nt":
        raise RuntimeError("자동 PC 정보 탐지는 Windows에서 실행할 수 있습니다.")

    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        POWERSHELL_QUERY,
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.strip() or "PowerShell 하드웨어 조회에 실패했습니다."
        raise RuntimeError(message)

    encoded = result.stdout.strip().splitlines()
    if not encoded:
        raise RuntimeError("Windows 하드웨어 정보를 읽지 못했습니다.")

    try:
        raw_json = base64.b64decode(encoded[-1], validate=True).decode("utf-8")
        return json.loads(raw_json)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Windows 하드웨어 정보를 해석하지 못했습니다.") from error


def match_cpu(name, cpu_catalog):
    target = normalize(clean_cpu_name(name))
    if not target:
        return None

    matches = []
    for item in cpu_catalog:
        token = normalize(item.get("name", ""))
        if token and token in target:
            matches.append(item)

    if not matches:
        return None
    return max(matches, key=lambda item: len(normalize(item.get("name", ""))))


def parse_number(value):
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def get_cpu_geekbench_score(cpu):
    if not cpu:
        return None

    if "geekbench6_multicore_score" in cpu:
        return parse_number(cpu.get("geekbench6_multicore_score"))

    if "geekbench6_multicore" in cpu:
        return parse_number(cpu.get("geekbench6_multicore"))

    benchmarks = cpu.get("benchmarks", {})
    if isinstance(benchmarks, dict):
        if "geekbench6_multicore_score" in benchmarks:
            return parse_number(benchmarks.get("geekbench6_multicore_score"))
        return parse_number(benchmarks.get("geekbench6_multicore"))

    return None


def is_reference_cpu_score(cpu):
    if not cpu:
        return False

    if "geekbench6_multicore_match_status" in cpu:
        return str(cpu.get("geekbench6_multicore_match_status", "")).upper() != "MATCHED"

    if "geekbench6_source" in cpu:
        source = cpu.get("geekbench6_source")
        return source is not None and source != "geekbench_processor_chart"

    benchmarks = cpu.get("benchmarks", {})
    if isinstance(benchmarks, dict) and "match_status" in benchmarks:
        return str(benchmarks.get("match_status", "")).lower() != "matched"

    return False


def match_gpu_candidates(name, gpu_catalog):
    target = normalize(name)
    exact = []

    for item in gpu_catalog:
        token = normalize(item.get("model", ""))
        if token and token in target:
            exact.append(item)

    if exact:
        return exact

    relaxed = []
    for item in gpu_catalog:
        model = re.sub(
            r"\s*(4|6|8|10|12|16|20|24|32)\s*GB\b",
            "",
            item.get("model", ""),
            flags=re.I,
        )
        token = normalize(model)
        if token and token in target:
            relaxed.append(item)

    return relaxed


def find_chipset(board_name, chipset_catalog):
    text = str(board_name or "")
    entries = sorted(chipset_catalog, key=lambda item: len(item.get("name", "")), reverse=True)

    for item in entries:
        chipset_name = item.get("name", "")
        if not chipset_name:
            continue
        pattern = rf"(?<![A-Za-z0-9]){re.escape(chipset_name)}(?![0-9])"
        if re.search(pattern, text, flags=re.I):
            return item

    return None


def choose_manual_cpu(cpu_catalog):
    typed = input("현재 CPU 모델명을 입력하세요 (예: Ryzen 7 5700X): ").strip()
    found = match_cpu(typed, cpu_catalog)
    if found:
        return found, None

    score = input(
        "DB에서 모델을 찾지 못했습니다. 현재 CPU의 Geekbench 6 멀티코어 점수를 입력하세요 (모르면 Enter): "
    ).strip()
    return None, parse_number(score)


def choose_gpu_candidate(candidates, detected_name):
    if len(candidates) == 1:
        return candidates[0]

    print(f"\n탐지된 GPU 이름({detected_name})만으로는 메모리 용량별 모델을 구분하기 어렵습니다.")
    for index, item in enumerate(candidates, 1):
        vram = item.get("vram", {}).get("capacity_gb", "?")
        score = item.get("benchmarks", {}).get("timespy_score")
        print(f" {index}. {item['model']} / VRAM {vram}GB / 타임스파이 {format_score(score)}")

    selected = input("현재 장착된 모델 번호를 입력하세요: ").strip()
    if selected.isdigit() and 1 <= int(selected) <= len(candidates):
        return candidates[int(selected) - 1]
    return None


def choose_manual_gpu(gpu_catalog):
    typed = input("현재 GPU 모델명을 입력하세요 (예: RX 9070): ").strip()
    candidates = match_gpu_candidates(typed, gpu_catalog)
    if candidates:
        selected = choose_gpu_candidate(candidates, typed)
        if selected:
            return selected, None

    score = input(
        "DB에서 모델을 찾지 못했습니다. 현재 GPU의 3DMark Time Spy 점수를 입력하세요 (모르면 Enter): "
    ).strip()
    return None, parse_number(score)


def format_score(value):
    if value is None:
        return "점수 없음"
    return f"{float(value):,.0f}점"


def format_gain(new_score, old_score):
    if not old_score:
        return ""
    gain = (new_score / old_score - 1) * 100
    return f"(+{gain:.1f}%)"


def detect_memory_type(code):
    mapping = {
        20: "DDR",
        21: "DDR2",
        24: "DDR3/DDR3L",
        26: "DDR4",
        34: "DDR5",
    }
    try:
        return mapping.get(int(code), f"미확인(SMBIOS {code})")
    except (TypeError, ValueError):
        return "미확인"


def memory_summary(ram_modules):
    modules = as_list(ram_modules)
    if not modules:
        return "RAM 정보를 읽지 못했습니다."

    total_bytes = sum(int(item.get("Capacity") or 0) for item in modules)
    speeds = [int(item.get("Speed")) for item in modules if item.get("Speed")]
    types = sorted({detect_memory_type(item.get("SMBIOSMemoryType")) for item in modules})
    total_gb = total_bytes / (1024 ** 3)
    speed_text = f"{min(speeds):,}MHz" if speeds else "속도 미확인"
    type_text = "/".join(types)
    return f"{total_gb:.0f}GB / {speed_text} / {type_text} / 모듈 {len(modules)}개"


def detected_memory_types(ram_modules):
    modules = as_list(ram_modules)
    result = set()
    for item in modules:
        memory_type = detect_memory_type(item.get("SMBIOSMemoryType"))
        if memory_type != "미확인" and not memory_type.startswith("미확인("):
            result.add(memory_type)
    return result


def memory_types_match(cpu_memory_types, board_memory_types, installed_memory_types):
    cpu_types = set(cpu_memory_types or [])
    board_types = set(board_memory_types or [])
    possible_types = cpu_types & board_types

    if not possible_types:
        return False
    if not installed_memory_types:
        return True

    for installed_type in installed_memory_types:
        if installed_type in possible_types:
            return True
        if installed_type == "DDR3/DDR3L" and "DDR3L" in possible_types:
            return True

    return False


def get_cpu_generation_support(cpu, chipset):
    generation = cpu.get("generation")
    platform_id = cpu.get("platform_id")
    records = chipset.get("cpu_generation_support", [])

    for record in records:
        values = record.get("cpu_generation_values", [])
        if record.get("platform_id") != platform_id or generation not in values:
            continue

        support_level = str(record.get("support_level", "")).lower()
        status = str(record.get("status", "")).upper()
        if support_level in ("not_supported", "unsupported") or status == "NOT_APPLICABLE":
            return False, False, record.get("note", "지원하지 않는 세대")

        return True, bool(record.get("bios_check_needed")), record.get("note", "")

    return False, False, "칩셋 DB에서 CPU 세대 지원 정보를 찾지 못했습니다."


def get_cpu_pcie_generation(cpu, chipset_db):
    if not cpu:
        return None

    for rule in chipset_db.get("cpu_pcie_reference_rules", []):
        if cpu.get("platform_id") not in rule.get("match_platform_ids", []):
            continue

        generations = rule.get("match_generation_values")
        if generations and cpu.get("generation") not in generations:
            continue

        exact_names = rule.get("match_exact_cpu_names")
        if exact_names and cpu.get("name") not in exact_names:
            continue

        value = rule.get("cpu_pcie_generation_num")
        if value is not None:
            return float(value)

    return None


def recommend_cpus(cpu_catalog, current_cpu, current_score, chipset, ram_modules):
    results = []
    if not chipset or current_score is None:
        return results

    current_platform = chipset.get("platform_id")
    board_memory_types = chipset.get("memory", {}).get("supported_types", [])
    installed_memory = detected_memory_types(ram_modules)
    if not current_platform or not board_memory_types:
        return results

    for item in cpu_catalog:
        if item.get("platform_id") != current_platform:
            continue
        if current_cpu and item.get("id") == current_cpu.get("id"):
            continue

        if not memory_types_match(
            item.get("supported_memory_types", []),
            board_memory_types,
            installed_memory,
        ):
            continue

        score = get_cpu_geekbench_score(item)
        if score is None or score <= current_score:
            continue

        supported, bios_check, support_note = get_cpu_generation_support(item, chipset)
        if not supported:
            continue

        results.append({
            "item": item,
            "score": score,
            "bios_check": bios_check,
            "support_note": support_note,
            "estimated": is_reference_cpu_score(item),
        })

    return sorted(results, key=lambda result: (result["estimated"], -result["score"]))


def recommend_gpus(gpu_catalog, current_score, chipset, cpu, chipset_db):
    results = []
    if current_score is None:
        return results

    pcie = chipset.get("pcie", {}) if chipset else {}
    slot = pcie.get("primary_gpu_slot", {})
    max_physical_lanes = slot.get("physical_lanes", 16)
    max_electrical_lanes = slot.get("electrical_lanes_typical", 16)
    chipset_pcie = pcie.get("cpu_slot_generation_ceiling_num")
    cpu_pcie = get_cpu_pcie_generation(cpu, chipset_db)

    for item in gpu_catalog:
        interface = item.get("interface", {})
        score = parse_number(item.get("benchmarks", {}).get("timespy_score"))
        physical_lanes = interface.get("physical_lanes")

        if score is None or score <= current_score:
            continue
        if physical_lanes is not None and max_physical_lanes is not None:
            if physical_lanes > max_physical_lanes:
                continue

        generations = [interface.get("generation_num"), chipset_pcie, cpu_pcie]
        generations = [float(value) for value in generations if value is not None]
        effective_generation = min(generations) if len(generations) == 3 else None

        gpu_lanes = interface.get("lanes")
        effective_lanes = (
            min(gpu_lanes, max_electrical_lanes)
            if gpu_lanes is not None and max_electrical_lanes is not None
            else None
        )

        results.append({
            "item": item,
            "score": score,
            "effective_generation": effective_generation,
            "effective_lanes": effective_lanes,
        })

    return sorted(results, key=lambda result: -result["score"])


def print_cpu_recommendations(results, current_score):
    print("\n[CPU 업그레이드 후보 - Geekbench 6 멀티코어]")
    if not results:
        print("현재 점수보다 높은 호환 가능 CPU 후보를 찾지 못했습니다.")
        return

    verified = [item for item in results if not item["estimated"]]
    estimated = [item for item in results if item["estimated"]]

    if verified:
        print("\nGeekbench 6 프로세서 차트 매칭 점수")
        for index, result in enumerate(verified, 1):
            cpu = result["item"]
            note = " / BIOS 버전 확인 필요" if result["bios_check"] else ""
            print(
                f" {index}. {cpu['name']} - {format_score(result['score'])} "
                f"{format_gain(result['score'], current_score)}"
            )
            print(
                f"    {cpu.get('platform_id', '플랫폼 정보 없음')} / "
                f"{' / '.join(cpu.get('supported_memory_types', []))} / "
                f"공식 메모리 지원: {cpu.get('official_memory_speed', '정보 없음')}{note}"
            )

    if estimated:
        print("\n참고용 점수 모델")
        for index, result in enumerate(estimated, 1):
            cpu = result["item"]
            note = " / BIOS 버전 확인 필요" if result["bios_check"] else ""
            print(
                f" {index}. {cpu['name']} - {format_score(result['score'])} "
                f"{format_gain(result['score'], current_score)} [참고 점수]"
            )
            print(
                f"    {cpu.get('platform_id', '플랫폼 정보 없음')} / "
                f"{' / '.join(cpu.get('supported_memory_types', []))} / "
                f"공식 메모리 지원: {cpu.get('official_memory_speed', '정보 없음')}{note}"
            )


def print_gpu_recommendations(results, current_score, psu_wattage):
    print("\n[GPU 업그레이드 후보 - 3DMark Time Spy]")
    if not results:
        print("현재 점수보다 높은 GPU 후보를 찾지 못했습니다.")
        return

    for index, result in enumerate(results, 1):
        gpu = result["item"]
        power = gpu.get("power", {})
        recommended_psu = power.get("recommended_system_psu_w")
        connectors = power.get("reference_power_connectors") or []

        if psu_wattage is None or recommended_psu is None:
            power_status = "파워 용량 확인 필요"
        elif psu_wattage >= recommended_psu:
            power_status = "입력한 파워 용량 기준 충족"
        else:
            power_status = "파워 용량 부족 가능성"

        pcie_text = "PCIe 링크 세대 확인 불가"
        if result["effective_generation"] is not None:
            pcie_text = (
                f"PCIe {result['effective_generation']:.1f} "
                f"x{result['effective_lanes']}로 동작 예상"
            )

        connector_text = ", ".join(connectors) if connectors else "커넥터 사양 확인 필요"
        psu_text = f"권장 파워 {recommended_psu}W" if recommended_psu else "권장 파워 정보 없음"

        print(
            f" {index}. {gpu['model']} - {format_score(result['score'])} "
            f"{format_gain(result['score'], current_score)}"
        )
        print(f"    VRAM {gpu.get('vram', {}).get('capacity_gb', '?')}GB / {pcie_text}")
        print(f"    {psu_text} / 기준 전원 커넥터: {connector_text} / {power_status}")


def main():
    print("=" * 66)
    print(" PC 성능 분석 및 업그레이드 추천 프로그램")
    print("=" * 66)

    try:
        cpu_db = load_database("cpu")
        gpu_db = load_database("gpu")
        chipset_db = load_database("chipset")
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"데이터베이스를 불러오지 못했습니다: {error}")
        print("파이썬 파일과 JSON 데이터베이스 3개를 같은 폴더에 두세요.")
        print("CPU: pc_compatibility_database_v1_4_geekbench6_multicore.json")
        print("GPU: gpu_compatibility_database_with_timespy.json")
        print("칩셋: chipset_compatibility_database (1).json")
        return

    cpu_catalog = cpu_db.get("cpu_catalog", [])
    gpu_catalog = gpu_db.get("gpu_catalog", [])
    chipset_catalog = chipset_db.get("chipset_catalog", [])

    db_info = cpu_db.get("database_info", {})
    if db_info.get("version"):
        print(f"CPU 데이터베이스 버전: {db_info.get('version')}")

    try:
        hardware = run_windows_detection()
        print("\nWindows 하드웨어 정보를 자동으로 읽었습니다.")
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        print(f"\n자동 탐지 안내: {error}")
        print("CPU와 GPU는 직접 입력하는 방식으로 진행합니다.")
        hardware = {
            "cpu": [],
            "gpu": [],
            "motherboard": [],
            "ram": [],
            "bios": [],
            "ram_array": [],
        }

    cpu_hw = (as_list(hardware.get("cpu")) or [{}])[0]
    gpu_hw_list = as_list(hardware.get("gpu"))
    board_hw = (as_list(hardware.get("motherboard")) or [{}])[0]
    bios_hw = (as_list(hardware.get("bios")) or [{}])[0]

    cpu_name = cpu_hw.get("Name", "")
    current_cpu = match_cpu(cpu_name, cpu_catalog) if cpu_name else None
    manual_cpu_score = None
    if not current_cpu:
        current_cpu, manual_cpu_score = choose_manual_cpu(cpu_catalog)

    gpu_matches = []
    for adapter in gpu_hw_list:
        adapter_name = adapter.get("Name", "")
        candidates = match_gpu_candidates(adapter_name, gpu_catalog)
        if candidates:
            selected_gpu = choose_gpu_candidate(candidates, adapter_name)
            if selected_gpu and all(existing.get("id") != selected_gpu.get("id") for existing in gpu_matches):
                gpu_matches.append(selected_gpu)

    manual_gpu_score = None
    if gpu_matches:
        current_gpu = max(
            gpu_matches,
            key=lambda item: parse_number(item.get("benchmarks", {}).get("timespy_score")) or 0,
        )
    else:
        current_gpu, manual_gpu_score = choose_manual_gpu(gpu_catalog)

    board_product = board_hw.get("Product", "")
    board_manufacturer = board_hw.get("Manufacturer", "")
    chipset = find_chipset(board_product, chipset_catalog) if board_product else None

    if not chipset:
        print(f"\n메인보드 제품명: {board_product or '자동 탐지되지 않음'}")
        typed_chipset = input("메인보드 칩셋을 입력하세요 (예: B550): ").strip()
        chipset = find_chipset(typed_chipset, chipset_catalog)

    current_cpu_score = manual_cpu_score
    cpu_score_entered_manually = manual_cpu_score is not None
    if current_cpu:
        current_cpu_score = get_cpu_geekbench_score(current_cpu)

    if current_cpu and current_cpu_score is None:
        typed_score = input(
            "현재 CPU의 Geekbench 6 멀티코어 점수를 입력하세요 (모르면 Enter): "
        ).strip()
        current_cpu_score = parse_number(typed_score)
        cpu_score_entered_manually = current_cpu_score is not None

    current_gpu_score = manual_gpu_score
    if current_gpu:
        current_gpu_score = parse_number(current_gpu.get("benchmarks", {}).get("timespy_score"))

    print("\n[현재 PC 정보]")
    if current_cpu:
        score_label = "사용자 입력 점수" if cpu_score_entered_manually else "프로세서 차트 점수"
        if is_reference_cpu_score(current_cpu) and not cpu_score_entered_manually:
            score_label = "참고 점수"
        print(
            f"CPU: {current_cpu.get('name')} / Geekbench 6 멀티코어 "
            f"{format_score(current_cpu_score)} ({score_label})"
        )
    elif cpu_name:
        print(f"CPU: {cpu_name} / DB에서 모델을 찾지 못함")
    else:
        print("CPU: 확인되지 않음")

    if current_gpu:
        print(f"GPU: {current_gpu.get('model')} / Time Spy {format_score(current_gpu_score)}")
        if len(gpu_matches) > 1:
            print("  여러 GPU가 탐지되어 DB 점수가 가장 높은 GPU를 비교 기준으로 사용했습니다.")
    elif gpu_hw_list:
        detected_names = ", ".join(item.get("Name", "알 수 없음") for item in gpu_hw_list)
        print(f"GPU: {detected_names} / DB에서 모델을 찾지 못함")
    else:
        print("GPU: 확인되지 않음")

    if chipset:
        print(f"메인보드 제조사: {board_manufacturer or '확인 불가'}")
        print(f"메인보드 모델: {board_product or '확인 불가'}")
        print(f"현재 메인보드 칩셋은 {chipset.get('name')}입니다.")
        print(f"소켓: {chipset.get('socket')} / 플랫폼: {chipset.get('platform_id')}")
        memory_types = chipset.get("memory", {}).get("supported_types", [])
        print(f"메모리 규격: {' / '.join(memory_types) or '확인 불가'}")
        pcie_ceiling = chipset.get("pcie", {}).get("cpu_slot_generation_ceiling_num")
        physical_lanes = chipset.get("pcie", {}).get("primary_gpu_slot", {}).get("physical_lanes", "?")
        print(
            f"주 그래픽 슬롯 기준: PCIe 최대 "
            f"{pcie_ceiling if pcie_ceiling is not None else '미확인'} / x{physical_lanes}"
        )
    else:
        print("메인보드 칩셋: DB에서 확인하지 못했습니다.")

    ram_modules = hardware.get("ram")
    print(f"RAM: {memory_summary(ram_modules)}")
    if bios_hw.get("SMBIOSBIOSVersion"):
        print(f"BIOS: {bios_hw.get('SMBIOSBIOSVersion')}")

    detected_psu = input("\n현재 파워서플라이 정격 용량(W)을 입력하세요 (모르면 Enter): ").strip()
    psu_wattage = parse_number(detected_psu)

    cpu_results = recommend_cpus(
        cpu_catalog,
        current_cpu,
        current_cpu_score,
        chipset,
        ram_modules,
    )
    gpu_results = recommend_gpus(
        gpu_catalog,
        current_gpu_score,
        chipset,
        current_cpu,
        chipset_db,
    )

    print_cpu_recommendations(cpu_results, current_cpu_score)
    print_gpu_recommendations(gpu_results, current_gpu_score, psu_wattage)

    print("\n[확인할 사항]")
    if chipset:
        print("- CPU 후보는 현재 칩셋의 플랫폼, 세대 지원 정보 및 메모리 규격을 기준으로 검색했습니다.")
        print("- 칩셋 DB만으로 보드의 특정 CPU 지원 여부를 확정할 수 없습니다. 메인보드 제조사 CPU 지원표와 최소 BIOS 버전을 확인하세요.")
        if chipset.get("memory", {}).get("selection") == "board_dependent":
            print("- 해당 칩셋은 메인보드 모델에 따라 메모리 규격이 달라질 수 있으므로 실제 보드 사양을 확인하세요.")
    else:
        print("- 칩셋을 확인하지 못해 CPU 업그레이드 후보가 제한될 수 있습니다.")

    print("- GPU의 PCIe 세대는 하위 호환되지만, 실제 슬롯 배선과 성능은 메인보드 모델 사양을 확인해야 합니다.")
    print("- GPU는 타임스파이 점수 외에도 케이스 길이, 전원 커넥터, 파워 품질과 여유 용량을 확인하세요.")
    print("- CPU와 GPU 점수는 서로 다른 벤치마크이므로 두 부품의 점수를 직접 비교하면 안 됩니다.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n사용자가 프로그램을 종료했습니다.")
        sys.exit(0)
