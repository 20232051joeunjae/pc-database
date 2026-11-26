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
        "pc_compatibility_database_with_geekbench6.json",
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
    for filename in DB_CANDIDATES[kind]:
        path = BASE_DIR / filename
        if not path.exists():
            path = Path.cwd() / filename
        if path.exists():
            with path.open("r", encoding="utf-8-sig") as file:
                return json.load(file)
    names = " 또는 ".join(DB_CANDIDATES[kind])
    raise FileNotFoundError(f"{kind} 데이터베이스 파일을 찾지 못했습니다. 필요한 파일: {names}")


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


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
    raw_json = base64.b64decode(encoded[-1]).decode("utf-8")
    return json.loads(raw_json)


def match_cpu(name, cpu_catalog):
    target = normalize(name)
    matches = []
    for item in cpu_catalog:
        token = normalize(item.get("name", ""))
        if token and token in target:
            matches.append(item)
    if not matches:
        return None
    return max(matches, key=lambda item: len(normalize(item.get("name", ""))))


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
        model = re.sub(r"\s*(4|6|8|10|12|16|20|24|32)\s*GB\b", "", item.get("model", ""), flags=re.I)
        token = normalize(model)
        if token and token in target:
            relaxed.append(item)
    return relaxed


def find_chipset(board_name, chipset_catalog):
    text = str(board_name or "")
    entries = sorted(chipset_catalog, key=lambda item: len(item.get("name", "")), reverse=True)
    for item in entries:
        name = re.escape(item.get("name", ""))
        pattern = rf"(?<![A-Za-z0-9]){name}(?![0-9])"
        if re.search(pattern, text, flags=re.I):
            return item
    return None


def choose_manual_cpu(cpu_catalog):
    typed = input("현재 CPU 모델명을 입력하세요 (예: Ryzen 7 5700X): ").strip()
    found = match_cpu(typed, cpu_catalog)
    if found:
        return found, None
    score = input("DB에서 모델을 찾지 못했습니다. 현재 CPU의 Geekbench 6 멀티코어 점수를 입력하세요 (모르면 Enter): ").strip()
    return None, parse_number(score)


def choose_gpu_candidate(candidates, detected_name):
    if len(candidates) == 1:
        return candidates[0]
    print(f"\n탐지된 GPU 이름({detected_name})만으로는 메모리 용량별 모델을 구분하기 어렵습니다.")
    for index, item in enumerate(candidates, 1):
        vram = item.get("vram", {}).get("capacity_gb", "?")
        print(f" {index}. {item['model']} / VRAM {vram}GB / 타임스파이 {format_score(item.get('benchmarks', {}).get('timespy_score'))}")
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
    score = input("DB에서 모델을 찾지 못했습니다. 현재 GPU의 3DMark Time Spy 점수를 입력하세요 (모르면 Enter): ").strip()
    return None, parse_number(score)


def parse_number(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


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


def get_cpu_generation_support(cpu, chipset):
    generation = cpu.get("generation")
    platform_id = cpu.get("platform_id")
    records = chipset.get("cpu_generation_support", [])
    for record in records:
        values = record.get("cpu_generation_values", [])
        if record.get("platform_id") == platform_id and generation in values:
            if record.get("support_level") == "not_supported":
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


def recommend_cpus(cpu_catalog, current_cpu, current_score, chipset):
    results = []
    if not chipset or chipset.get("platform_id") != "amd_am4":
        return results
    if "DDR4" not in chipset.get("memory", {}).get("supported_types", []):
        return results
    if current_score is None:
        return results

    for item in cpu_catalog:
        if item.get("platform_id") != "amd_am4":
            continue
        if "DDR4" not in item.get("supported_memory_types", []):
            continue
        if current_cpu and item.get("id") == current_cpu.get("id"):
            continue
        benchmark = item.get("benchmarks", {})
        score = parse_number(benchmark.get("geekbench6_multicore"))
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
            "estimated": benchmark.get("match_status") != "matched",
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
        effective_lanes = min(gpu_lanes, max_electrical_lanes) if gpu_lanes is not None and max_electrical_lanes is not None else None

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
        print("현재 점수보다 높은 AM4·DDR4 CPU 후보를 찾지 못했습니다.")
        return

    verified = [item for item in results if not item["estimated"]]
    estimated = [item for item in results if item["estimated"]]

    if verified:
        print("\n점수 매칭 완료 모델")
        for index, result in enumerate(verified, 1):
            cpu = result["item"]
            note = " / BIOS 버전 확인 필요" if result["bios_check"] else ""
            print(f" {index}. {cpu['name']} - {format_score(result['score'])} {format_gain(result['score'], current_score)}")
            print(f"    AM4 / DDR4 / 공식 메모리 지원: {cpu.get('official_memory_speed', '정보 없음')}{note}")
    if estimated:
        print("\n참고 점수 모델 (DB의 match_status가 not_collected)")
        for index, result in enumerate(estimated, 1):
            cpu = result["item"]
            note = " / BIOS 버전 확인 필요" if result["bios_check"] else ""
            print(f" {index}. {cpu['name']} - {format_score(result['score'])} {format_gain(result['score'], current_score)} [참고 점수]")
            print(f"    AM4 / DDR4 / 공식 메모리 지원: {cpu.get('official_memory_speed', '정보 없음')}{note}")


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
            pcie_text = f"PCIe {result['effective_generation']:.1f} x{result['effective_lanes']}로 동작 예상"
        connector_text = ", ".join(connectors) if connectors else "커넥터 사양 확인 필요"
        psu_text = f"권장 파워 {recommended_psu}W" if recommended_psu else "권장 파워 정보 없음"
        print(f" {index}. {gpu['model']} - {format_score(result['score'])} {format_gain(result['score'], current_score)}")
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
    except (OSError, json.JSONDecodeError) as error:
        print(f"데이터베이스를 불러오지 못했습니다: {error}")
        print("파이썬 파일과 JSON 데이터베이스 3개를 같은 폴더에 두세요.")
        return

    cpu_catalog = cpu_db.get("cpu_catalog", [])
    gpu_catalog = gpu_db.get("gpu_catalog", [])
    chipset_catalog = chipset_db.get("chipset_catalog", [])

    try:
        hardware = run_windows_detection()
        print("\nWindows 하드웨어 정보를 자동으로 읽었습니다.")
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        print(f"\n자동 탐지 안내: {error}")
        print("CPU와 GPU는 직접 입력하는 방식으로 진행합니다.")
        hardware = {"cpu": [], "gpu": [], "motherboard": [], "ram": [], "bios": [], "ram_array": []}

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
        current_gpu = max(gpu_matches, key=lambda item: parse_number(item.get("benchmarks", {}).get("timespy_score")) or 0)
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
    if current_cpu:
        current_cpu_score = parse_number(current_cpu.get("benchmarks", {}).get("geekbench6_multicore"))
    if current_cpu and current_cpu_score is None:
        typed_score = input("현재 CPU의 Geekbench 6 멀티코어 점수를 입력하세요 (모르면 Enter): ").strip()
        current_cpu_score = parse_number(typed_score)
    current_gpu_score = manual_gpu_score
    if current_gpu:
        current_gpu_score = parse_number(current_gpu.get("benchmarks", {}).get("timespy_score"))

    print("\n[현재 PC 정보]")
    if current_cpu:
        print(f"CPU: {current_cpu.get('name')} / Geekbench 6 멀티코어 {format_score(current_cpu_score)}")
        if current_cpu.get("benchmarks", {}).get("match_status") != "matched":
            print("  현재 CPU 점수는 DB에서 실측 매칭이 완료되지 않은 참고값입니다.")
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
        print(f"메모리 규격: {' / '.join(chipset.get('memory', {}).get('supported_types', [])) or '확인 불가'}")
        pcie_ceiling = chipset.get("pcie", {}).get("cpu_slot_generation_ceiling_num")
        print(f"주 그래픽 슬롯 기준: PCIe 최대 {pcie_ceiling if pcie_ceiling is not None else '미확인'} / x{chipset.get('pcie', {}).get('primary_gpu_slot', {}).get('physical_lanes', '?')}")
    else:
        print("메인보드 칩셋: DB에서 확인하지 못했습니다.")

    print(f"RAM: {memory_summary(hardware.get('ram'))}")
    if bios_hw.get("SMBIOSBIOSVersion"):
        print(f"BIOS: {bios_hw.get('SMBIOSBIOSVersion')}")
    detected_psu = input("\n현재 파워서플라이 정격 용량(W)을 입력하세요 (모르면 Enter): ").strip()
    psu_wattage = parse_number(detected_psu)

    cpu_results = recommend_cpus(cpu_catalog, current_cpu, current_cpu_score, chipset)
    gpu_results = recommend_gpus(gpu_catalog, current_gpu_score, chipset, current_cpu, chipset_db)

    print_cpu_recommendations(cpu_results, current_cpu_score)
    print_gpu_recommendations(gpu_results, current_gpu_score, psu_wattage)

    print("\n[확인할 사항]")
    if chipset and chipset.get("platform_id") == "amd_am4":
        print("- CPU 목록은 AM4 소켓과 DDR4 메모리를 기준으로 걸렀습니다.")
        print("- 칩셋 DB만으로 보드의 특정 CPU 지원 여부를 확정할 수 없습니다. 메인보드 제조사 CPU 지원표와 최소 BIOS 버전을 확인하세요.")
    else:
        print("- 현재 칩셋이 AM4로 확인되지 않아 AM4 CPU 추천 목록을 만들지 못했을 수 있습니다.")
    print("- GPU의 PCIe 세대는 하위 호환되지만, 실제 슬롯 배선과 성능은 메인보드 모델 사양을 확인해야 합니다.")
    print("- GPU는 타임스파이 점수 외에도 케이스 길이, 전원 커넥터, 파워 품질과 여유 용량을 확인하세요.")
    print("- CPU와 GPU 점수는 서로 다른 벤치마크이므로 두 부품의 점수를 직접 비교하면 안 됩니다.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n사용자가 프로그램을 종료했습니다.")
        sys.exit(0)
