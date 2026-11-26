"""
Raspberry Pi側 (eye-in-hand): マーカーのロボットベース座標を求め、確認または移動する。

    T_base_marker = T_base_flange × T_flange_cam × T_cam_marker

  T_base_flange : 今のロボットの get_coords()
  T_flange_cam  : hand_eye.json (calibration_handeye_pi.py で作成)
  T_cam_marker  : Windows側から届くマーカー姿勢 (rvec / tvec_m)

重要:
  * 計算に使うのは「ロボットが止まっているとき」のデータだけにする(動作中は座標と画像の時刻がずれる)。
  * 最初は CHECK_ONLY = True で、計算したベース座標を表示するだけにする。
    手でハンドの先端をマーカー中心に合わせて get_coords() と比べ、誤差を確認してから動かすこと。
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
N_SAMPLES = 20
SERIAL_PORT = "/dev/ttyAMA0"
BAUD = 115200
HAND_EYE_FILE = "hand_eye.json"
SETTLE_TIME_S = 3.0     # Enter後、アームのたわみ・揺れが収まるまで待つ時間 [秒]
MAX_DRIFT_MM = 1.0      # 計測中にロボット位置がこれ以上動いたら中止する [mm]
MAX_DRIFT_DEG = 0.5     # 同じく角度 [度]

CHECK_ONLY = True          # True: 表示のみ(動かさない) / False: 確認後に移動する

# 移動する場合の設定
TARGET_ORIENTATION = [-180.0, 0.0, 0.0]   # [rx, ry, rz] 度。掴みたい姿勢で get_coords() の後半3値を書き写す
TOOL_LENGTH_Z = 0.0        # フランジ面から先端までの長さ [mm]。先端をマーカー上に置くための高さ補正
                           # (ハンドが真下を向いている姿勢でのみ有効)
Z_OFFSET = 0.0             # さらに上げたい高さ [mm]
APPROACH_HEIGHT = 60.0     # 目標の上で一度止まる高さ [mm]
SPEED = 20                 # 0-100。最初は低速で
LIMITS = {"x": (100, 300), "y": (-200, 200), "z": (100, 350)}  # ベース座標の安全範囲 [mm]。実機に合わせて調整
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
    Rs, ts = [], []
    last = latest["count"]
    t0 = time.time()
    while len(Rs) < N_SAMPLES:
        if time.time() - t0 > 10:
            return None
        if latest["count"] != last:
            last = latest["count"]
            Rs.append(cv2.Rodrigues(latest["rvec"])[0])
            ts.append(latest["tvec"].copy())
        time.sleep(0.005)
    return mean_rotation(np.array(Rs)), np.median(np.array(ts), axis=0)


def make_T(R, t):
    T = np.eye(4)
    T[:3, :3] = R
    T[:3, 3] = np.asarray(t).reshape(3)
    return T


def read_coords(mc):
    for _ in range(10):
        c = mc.get_coords()
        if c and len(c) == 6:
            return np.array(c, dtype=float)
        time.sleep(0.2)
    return None


def in_limits(p):
    return all(LIMITS[k][0] <= v <= LIMITS[k][1] for k, v in zip("xyz", p))


def main():
    with open(HAND_EYE_FILE) as f:
        he = json.load(f)
    T_fc = np.array(he["T_flange_cam"])
    order = he["euler_order"]
    print(f"ハンドアイ読み込み: euler={order}, キャリブレーションRMS={he['rms_mm']:.2f} mm")

    threading.Thread(target=udp_thread, daemon=True).start()
    mc = MyCobot320(SERIAL_PORT, BAUD)
    time.sleep(0.5)

    input("ロボットを停止させ、マーカーがカメラに映る姿勢にして Enter > ")
    print(f"{SETTLE_TIME_S:.1f}秒待ちます(アームに触れないでください)")
    time.sleep(SETTLE_TIME_S)
    coords = read_coords(mc)
    pose = sample_marker_pose()
    coords_after = read_coords(mc)
    if coords is None or coords_after is None or pose is None:
        print("ロボット座標またはマーカー姿勢を取得できませんでした")
        return
    drift_mm = float(np.linalg.norm(coords_after[:3] - coords[:3]))
    drift_deg = float(np.abs((coords_after[3:] - coords[3:] + 180.0) % 360.0 - 180.0).max())
    if drift_mm > MAX_DRIFT_MM or drift_deg > MAX_DRIFT_DEG:
        print(f"計測中にアームが動いていました(位置 {drift_mm:.2f} mm / 角度 {drift_deg:.2f} 度)。"
              "SETTLE_TIME_S を長くして、もう一度実行してください")
        return
    R_cm, t_cm = pose

    T_bf = make_T(euler_to_matrix(order, coords[3:]), coords[:3])
    T_bm = T_bf @ T_fc @ make_T(R_cm, t_cm)
    marker_base = T_bm[:3, 3]
    print(f"現在のロボット座標      : {np.round(coords, 1)}")
    print(f"マーカーのベース座標 [mm]: {np.round(marker_base, 1)}")

    if CHECK_ONLY:
        print("\n確認用: 手でハンドの先端をマーカー中心に合わせ、get_coords() の x,y,z と比べてください。")
        return

    target = marker_base.copy()
    target[2] += TOOL_LENGTH_Z + Z_OFFSET
    above = target + np.array([0.0, 0.0, APPROACH_HEIGHT])
    if not (in_limits(target) and in_limits(above)):
        print(f"作業範囲外のため移動しません: target={np.round(target, 1)}")
        return
    print(f"移動先(フランジ) [mm]: {np.round(target, 1)} / 手前: {np.round(above, 1)}")
    if input("この位置へ移動しますか? (y/N) > ").strip().lower() != "y":
        return

    mc.sync_send_coords(list(above) + TARGET_ORIENTATION, SPEED, 1)   # 目標の上へ
    mc.sync_send_coords(list(target) + TARGET_ORIENTATION, SPEED, 1)  # 降下


if __name__ == "__main__":
    main()