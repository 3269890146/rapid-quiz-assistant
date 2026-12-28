"""按 2027 答题版 F.1.3.2 计算氢耗和氢气贡献率。给出全场分段界点时才计算效率分。"""
import argparse
import math


def indicators(before, after, capacity, laps):
    """称重用克，额定容量用 kWh 的数值。先检查有效圈和分母，避免得到无意义的比值。"""
    if not all(math.isfinite(x) for x in (before, after, capacity)):
        raise ValueError("质量与电池容量须为有限数值。")
    if before < after or after < 0 or capacity < 0 or laps <= 0:
        raise ValueError("请检查称重顺序、额定容量和有效圈数。")
    used = before - after
    total = used + 70 * capacity ** 1.5
    if total == 0:
        raise ValueError("总等效氢耗为零，无法计算贡献率。")
    return used, total / laps, used / total


def segment_score(value, limits, higher_is_better):
    """把两个指标统一为从优到差递增，再分别在 100、60、10 分之间线性插值。"""
    sign = -1 if higher_is_better else 1
    best, median, worst = (x * sign for x in limits)
    x = value * sign
    if not all(math.isfinite(v) for v in (best, median, worst)) or not best < median < worst:
        raise ValueError("请按最佳、中位、最差提供三个不同的界点。界点重合时须另核规则。")
    if not best <= x <= worst:
        raise ValueError("本车数值超出给定区间，请核实界点和单位。")
    if x <= median:
        return 100 - 40 * (x - best) / (median - best)
    return 60 - 50 * (x - median) / (worst - median)


def main():
    """先判断参评资格，未提供全场数据时仅展示可复核的三个指标。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=float, help="赛前瓶组质量，g")
    parser.add_argument("after", type=float, help="赛后瓶组质量，g")
    parser.add_argument("capacity", type=float, help="动力电池额定容量，kWh")
    parser.add_argument("laps", type=int, help="有效圈数")
    parser.add_argument("--restart-failed", action="store_true", help="赛后重启失败且无法行驶")
    parser.add_argument("--mh", type=float, nargs=3, metavar=("最佳", "中位", "最差"), help="每圈等效氢耗，从小到大")
    parser.add_argument("--eta", type=float, nargs=3, metavar=("最佳", "中位", "最差"), help="氢气贡献率，从大到小，使用小数")
    args = parser.parse_args()
    if args.laps < 0:
        parser.error("有效圈数不能为负。")
    if not args.laps or args.restart_failed:
        print("效率评分 0 分（零有效圈或赛后重启失败且无法行驶）。")
        return
    if bool(args.mh) != bool(args.eta):
        parser.error("计算效率分须同时提供 --mh 和 --eta。")
    try:
        used, mh, eta = indicators(args.before, args.after, args.capacity, args.laps)
        print(f"耗氢量 {used:g} g，每圈等效氢耗 {mh:.4f} g，氢气贡献率 {eta:.6f}。")
        if args.mh:
            score = 0.7 * segment_score(mh, args.mh, False) + 0.3 * segment_score(eta, args.eta, True)
            print(f"效率评分 {score:.4f} 分。")
    except (ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
