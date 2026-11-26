"""
Raspberry Pi側: eye-in-hand ハンドアイ・キャリブレーション
カメラ(ハンドに固定)とハンド(フランジ)の位置関係 T_flange_cam を求めて hand_eye.json に保存する。

事前準備:
    pip install numpy 'opencv-python<5' pymycobot
    Windows側で sender_windows_handeye.py を起動しておく。

手順:
  1. マーカーを机に固定する (キャリブレーション中は絶対に動かさない)
  2. Enter: サーボを脱力 -> 手でアームを動かし、マーカーがカメラに映る姿勢にする
     -> Enter で姿勢を固定し、ロボット座標とマーカーの姿勢(30フレーム分)を記録
  3. 手首の向きを大きく変えながら 10〜15 姿勢ぶん繰り返す
     (位置だけ変えて向きが同じだと回転が求まらない。マーカーは20〜40度ほど傾けて見るのが安定)
  4. c で計算・保存

単位は mm / 度 (myCobot) に統一。カメラ側の m は mm に直して扱う。
"""
import json
import socket
import threading
import time

import cv2
import numpy as np
from pymycobot import MyCobot320

# ===== 設定 =====
UDP_PORT = 5005
MARKER_ID = 0
N_SAMPLES = 30
SERIAL_PORT = "/dev/ttyAMA0"
BAUD = 115200
OUT_FILE = "hand_eye.json"
SETTLE_TIME_S = 4.0     # サーボ固定後、アームのたわみ・揺れが収まるまで待つ時間 [秒]
MAX_DRIFT_MM = 1.0      # 記録の前後でロボット位置がこれ以上動いたら、その姿勢は破棄する [mm]
MAX_DRIFT_DEG = 0.5     # 同じく角度 [度]
# get_coords の rx,ry,rz のオイラー角の解釈。公式資料で順序を確認できなかったため、候補を全部試して
# ばらつきが最小になるものを採用する。
EULER_CANDIDATES = ["xyz", "XYZ", "zyx", "ZYX"]
METHODS = {
    "TSAI": cv2.CALIB_HAND_EYE_TSAI,
    "PARK": cv2.CALIB_HAND_EYE_PARK,
    "DANIILIDIS": cv2.CALIB_HAND_EYE_DANIILIDIS,
}
# =================


def _rot_axis(axis, deg):
    a = np.radians(deg)
    c, s = np.cos(a), np.sin(a)
    if axis == "x":
        return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])
    if axis == "y":
        return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def euler_to_matrix(order, angles_deg):
    """オイラー角(度) -> 回転行列 (scipy不要)。小文字=固定軸まわり(extrinsic) / 大文字=回転後の軸まわり(intrinsic)"""
    Rs = [_rot_axis(ax, ang) for ax, ang in zip(order.lower(), angles_deg)]
    if order.islower():
        return Rs[2] @ Rs[1] @ Rs[0]
    return Rs[0] @ Rs[1] @ Rs[2]


latest = {"count": 0, "rvec": None, "tvec": None}


def udp_thread():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", UDP_PORT))
    while True:
        data, _ = sock.recvfrom(4096)
        try:
            msg = json.loads(data.decode("utf-8"))
        except json.JSONDecodeError:
            continue
        for m in msg["markers"]:
            if m["id"] == MARKER_ID and "rvec" in m:
                latest["rvec"] = np.array(m["rvec"], dtype=float)
                latest["tvec"] = np.array(m["tvec_m"], dtype=float) * 1000.0  # mm
                latest["count"] += 1


def mean_rotation(Rs):
    U, _, Vt = np.linalg.svd(np.mean(Rs, axis=0))
    R = U @ Vt
    if np.linalg.det(R) < 0:
        U[:, -1] *= -1
        R = U @ Vt
    return R


def sample_marker_pose():
    """マーカー姿勢をN_SAMPLES回集め、(R_cam_marker, t_cam_marker[mm]) を返す"""
    Rs, ts = [], []
    last = latest["count"]
    t0 = time.time()
    while len(Rs) < N_SAMPLES:
        if time.time() - t0 > 15:
            return None
        if latest["count"] != last:
            last = latest["count"]
            Rs.append(cv2.Rodrigues(latest["rvec"])[0])
            ts.append(latest["tvec"].copy())
        time.sleep(0.005)
    return mean_rotation(np.array(Rs)), np.median(np.array(ts), axis=0)


def read_coords(mc):
    for _ in range(10):
        c = mc.get_coords()
        if c and len(c) == 6:
            return np.array(c, dtype=float)
        time.sleep(0.2)
    return None


def make_T(R, t):
    T = np.eye(4)
    T[:3, :3] = R
    T[:3, 3] = np.asarray(t).reshape(3)
    return T


def solve(samples, euler_order, method):
    """samples: [(coords6, R_cm, t_cm)]  ->  (T_flange_cam, 位置ばらつき情報)"""
    R_g2b, t_g2b, R_t2c, t_t2c = [], [], [], []
    for coords, R_cm, t_cm in samples:
        R_g2b.append(euler_to_matrix(euler_order, coords[3:]))
        t_g2b.append(coords[:3].reshape(3, 1))
        R_t2c.append(R_cm)
        t_t2c.append(t_cm.reshape(3, 1))
    R, t = cv2.calibrateHandEye(R_g2b, t_g2b, R_t2c, t_t2c, method=method)
    T_fc = make_T(R, t)

    # 検証: どの姿勢でも、マーカーのベース座標は同じになるはず
    P = []
    for coords, R_cm, t_cm in samples:
        T_bf = make_T(euler_to_matrix(euler_order, coords[3:]), coords[:3])
        P.append((T_bf @ T_fc @ make_T(R_cm, t_cm))[:3, 3])
    P = np.array(P)
    dev = np.linalg.norm(P - P.mean(axis=0), axis=1)
    return T_fc, float(np.sqrt(np.mean(dev ** 2))), float(dev.max())


def main():
    if not hasattr(cv2, "calibrateHandEye"):
        print(f"このOpenCV ({cv2.__version__}) には cv2.calibrateHandEye がありません。"
              "opencv-python 4.x (例: pip install 'opencv-python<5') を使ってください")
        return
    threading.Thread(target=udp_thread, daemon=True).start()
    mc = MyCobot320(SERIAL_PORT, BAUD)
    time.sleep(0.5)

    samples = []
    while True:
        cmd = input(f"[{len(samples)}姿勢] Enter=記録 / d=最後を削除 / c=計算して保存 / q=終了 > ").strip().lower()
        if cmd == "q":
            break
        if cmd == "d":
            if samples:
                samples.pop()
            continue

        if cmd == "c":
            if len(samples) < 5:
                print("最低5姿勢必要です(10〜15姿勢を推奨)")
                continue
            results = []
            for order in EULER_CANDIDATES:
                for name, m in METHODS.items():
                    try:
                        T_fc, rms, mx = solve(samples, order, m)
                        results.append((rms, mx, order, name, T_fc))
                    except cv2.error as e:
                        print(f"  {order}/{name}: 失敗 ({e})")
            if not results:
                print("計算に失敗しました。姿勢を増やして、向きを大きく変えてください")
                continue
            results.sort(key=lambda r: r[0])
            print("\nオイラー角順序 / 手法 : マーカーのベース座標のばらつき(RMS / 最大) [mm]")
            for rms, mx, order, name, _ in results:
                print(f"  {order:>4} / {name:<10}: {rms:7.2f} / {mx:7.2f}")
            rms, mx, order, name, T_fc = results[0]
            print(f"\n採用: {order} / {name}  (RMS {rms:.2f} mm, 最大 {mx:.2f} mm)")
            print("T_flange_cam [mm] =\n", np.round(T_fc, 4))
            if rms > 10:
                print("※ばらつきが大きいです。マーカーが動いていないか、姿勢の取り方(向きの変化)、"
                      "カメラの固定、MARKER_LENGTH_M を確認してください")
            with open(OUT_FILE, "w") as f:
                json.dump({"euler_order": order, "method": name,
                           "T_flange_cam": T_fc.tolist(), "rms_mm": rms, "max_mm": mx}, f, indent=2)
            print(f"{OUT_FILE} に保存しました")
            continue

        # --- 姿勢の記録 ---
        mc.release_all_servos()
        input("  手でアームを支えて動かし、マーカーが映る姿勢にして Enter(サーボを固定します) > ")
        try:
            mc.focus_all_servos()
        except Exception:
            pass
        print(f"  サーボを固定しました。{SETTLE_TIME_S:.1f}秒待ちます(アームから手を離してください)")
        time.sleep(SETTLE_TIME_S)  # たわみ・揺れが収まるのを待つ

        coords = read_coords(mc)
        pose = sample_marker_pose()
        coords_after = read_coords(mc)
        if coords is None or coords_after is None or pose is None:
            print("記録に失敗しました(ロボット座標かマーカー受信を確認)。やり直してください")
            continue
        # 記録中にアームが動いていないかを確認 (角度は ±180 の折り返しを考慮)
        drift_mm = float(np.linalg.norm(coords_after[:3] - coords[:3]))
        drift_deg = float(np.abs((coords_after[3:] - coords[3:] + 180.0) % 360.0 - 180.0).max())
        if drift_mm > MAX_DRIFT_MM or drift_deg > MAX_DRIFT_DEG:
            print(f"  記録中にアームが動いていました(位置 {drift_mm:.2f} mm / 角度 {drift_deg:.2f} 度)。"
                  "破棄しました。SETTLE_TIME_S を長くするか、やり直してください")
            continue
        R_cm, t_cm = pose
        samples.append((coords, R_cm, t_cm))
        print(f"  ロボット {np.round(coords, 1)} / マーカー位置 [mm] {np.round(t_cm, 1)}")


if __name__ == "__main__":
    main()