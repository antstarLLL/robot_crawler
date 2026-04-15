"""
Open X-Embodiment（OXE）元数据与下载相关常量。

- 项目页：<https://robotics-transformer-x.github.io/>
- **官方原生分发**：Google Cloud Storage + `gsutil`（见 DeepMind 仓库说明）。
- **本仓库 UI 默认路径**：Hugging Face `jxu124/OpenX-Embodiment` + `datasets.load_dataset`（便于镜像与国内网络；与 GCS 为并行来源，非 Google 官方管道）。

子集「分类 / 全名」与 HF README 中公开名称对齐，便于在界面中按机构与全名浏览。
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

from pathlib import Path

OXE_HF_REPO_ID = "jxu124/OpenX-Embodiment"
OXE_PROJECT_URL = "https://robotics-transformer-x.github.io/"
OXE_HF_PAGE_URL = f"https://huggingface.co/datasets/{OXE_HF_REPO_ID}"

# 官方仓库与 GCS（与 README 中 gsutil 示例一致）
OXE_OFFICIAL_GITHUB = "https://github.com/google-deepmind/open_x_embodiment"
OXE_GCS_BUCKET = "gdm-robotics-open-x-embodiment"
OXE_GCS_URI_PREFIX = f"gs://{OXE_GCS_BUCKET}"
# 部分讨论中提到的备选前缀（以官方/社区最新说明为准）
OXE_GCS_URI_PREFIX_ALT = "gs://gresearch/robotics"

# (分类, 数据集全名/公开名称, HF config)。分类按机构/项目归纳，便于「按全名」在排序后成组出现。
_OXE_RAW_ROWS: List[Tuple[str, str, str]] = [
    ("Google / DeepMind", "RT-1 Robot Action (fractal20220817_data)", "fractal20220817_data"),
    ("Google / DeepMind", "BC-Z", "bc_z"),
    ("Google / DeepMind", "Language Table", "language_table"),
    ("弗莱堡大学 Uni Freiburg", "QT-Opt (kuka)", "kuka"),
    ("弗莱堡大学 Uni Freiburg", "Franka Play (taco_play)", "taco_play"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley Bridge", "bridge"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley Cable Routing", "berkeley_cable_routing"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley AUTOLAB UR5", "berkeley_autolab_ur5"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley MVP (converted to RLDS)", "berkeley_mvp_converted_externally_to_rlds"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley RPT (converted to RLDS)", "berkeley_rpt_converted_externally_to_rlds"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley Fanuc Manipulation", "berkeley_fanuc_manipulation"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley GNM Recon", "berkeley_gnm_recon"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley GNM Cory Hall", "berkeley_gnm_cory_hall"),
    ("加州大学伯克利分校 UC Berkeley", "Berkeley GNM SAC SoN", "berkeley_gnm_sac_son"),
    ("南加州大学 USC", "Jaco Play", "jaco_play"),
    ("南加州大学 USC", "USC Cloth Sim (converted to RLDS)", "usc_cloth_sim_converted_externally_to_rlds"),
    ("纽约大学 NYU", "NYU Door Opening / VINN", "nyu_door_opening_surprising_effectiveness"),
    ("纽约大学 NYU", "NYU ROT (converted to RLDS)", "nyu_rot_dataset_converted_externally_to_rlds"),
    ("纽约大学 NYU", "NYU Franka Play (converted to RLDS)", "nyu_franka_play_dataset_converted_externally_to_rlds"),
    ("德克萨斯大学奥斯汀分校 UT Austin", "Austin VIOLA", "viola"),
    ("德克萨斯大学奥斯汀分校 UT Austin", "Austin BUDS (converted to RLDS)", "austin_buds_dataset_converted_externally_to_rlds"),
    ("德克萨斯大学奥斯汀分校 UT Austin", "Austin Sailor (converted to RLDS)", "austin_sailor_dataset_converted_externally_to_rlds"),
    ("德克萨斯大学奥斯汀分校 UT Austin", "Austin Sirius (converted to RLDS)", "austin_sirius_dataset_converted_externally_to_rlds"),
    ("德克萨斯大学奥斯汀分校 UT Austin", "UT Austin Mutex", "utaustin_mutex"),
    ("斯坦福大学 Stanford", "Stanford Kuka Multimodal (converted to RLDS)", "stanford_kuka_multimodal_dataset_converted_externally_to_rlds"),
    ("斯坦福大学 Stanford", "Stanford HYDRA (converted to RLDS)", "stanford_hydra_dataset_converted_externally_to_rlds"),
    ("斯坦福大学 Stanford", "Stanford MaskVIT (converted to RLDS)", "stanford_mask_vit_converted_externally_to_rlds"),
    ("斯坦福大学 Stanford", "Stanford Robocook", "stanford_robocook_converted_externally_to_rlds"),
    ("哥伦比亚大学 Columbia", "Columbia CAIRLab PushT Real", "columbia_cairlab_pusht_real"),
    ("卡内基梅隆大学 CMU", "Roboturk", "roboturk"),
    ("卡内基梅隆大学 CMU", "CMU Franka Exploration (converted to RLDS)", "cmu_franka_exploration_dataset_converted_externally_to_rlds"),
    ("卡内基梅隆大学 CMU", "CMU Playing With Food", "cmu_playing_with_food"),
    ("卡内基梅隆大学 CMU", "CMU Play Fusion", "cmu_play_fusion"),
    ("卡内基梅隆大学 CMU", "CMU Stretch", "cmu_stretch"),
    ("卡内基梅隆大学 CMU", "IAMLAB CMU Pickup Insert (converted to RLDS)", "iamlab_cmu_pickup_insert_converted_externally_to_rlds"),
    ("加州大学圣迭戈分校 UCSD", "UCSD Kitchen (converted to RLDS)", "ucsd_kitchen_dataset_converted_externally_to_rlds"),
    ("加州大学圣迭戈分校 UCSD", "UCSD Pick and Place (converted to RLDS)", "ucsd_pick_and_place_dataset_converted_externally_to_rlds"),
    ("东京大学 UTokyo", "UTokyo PR2 Opening Fridge (converted to RLDS)", "utokyo_pr2_opening_fridge_converted_externally_to_rlds"),
    ("东京大学 UTokyo", "UTokyo PR2 Tabletop Manipulation (converted to RLDS)", "utokyo_pr2_tabletop_manipulation_converted_externally_to_rlds"),
    ("东京大学 UTokyo", "UTokyo Saytap (converted to RLDS)", "utokyo_saytap_converted_externally_to_rlds"),
    ("东京大学 UTokyo", "UTokyo xArm Pick and Place (converted to RLDS)", "utokyo_xarm_pick_and_place_converted_externally_to_rlds"),
    ("东京大学 UTokyo", "UTokyo xArm Bimanual (converted to RLDS)", "utokyo_xarm_bimanual_converted_externally_to_rlds"),
    ("东京大学 UTokyo", "Tokyo U LSMO (converted to RLDS)", "tokyo_u_lsmo_converted_externally_to_rlds"),
    ("韩国科学技术院 KAIST", "KAIST Nonprehensile (converted to RLDS)", "kaist_nonprehensile_converted_externally_to_rlds"),
    ("德国宇航中心 DLR", "DLR SARA Pour (converted to RLDS)", "dlr_sara_pour_converted_externally_to_rlds"),
    ("德国宇航中心 DLR", "DLR SARA Grid Clamp (converted to RLDS)", "dlr_sara_grid_clamp_converted_externally_to_rlds"),
    ("德国宇航中心 DLR", "DLR EDAN Shared Control (converted to RLDS)", "dlr_edan_shared_control_converted_externally_to_rlds"),
    ("亚利桑那州立大学 ASU", "ASU Table Top (converted to RLDS)", "asu_table_top_converted_externally_to_rlds"),
    ("苏黎世联邦理工 ETH Zurich", "ETH Agent Affordances", "eth_agent_affordances"),
    ("帝国理工学院 Imperial College London", "Imperial Sawyer Wrist Cam", "imperialcollege_sawyer_wrist_cam"),
    ("伊利诺伊大学 UIUC", "UIUC D3Field", "uiuc_d3field"),
    ("仿真与其它 Multi / Sim / RoboNet", "ManiSkill (converted to RLDS)", "maniskill_dataset_converted_externally_to_rlds"),
    ("仿真与其它 Multi / Sim / RoboNet", "Furniture Bench (converted to RLDS)", "furniture_bench_dataset_converted_externally_to_rlds"),
    ("仿真与其它 Multi / Sim / RoboNet", "TOTO Benchmark", "toto"),
    ("仿真与其它 Multi / Sim / RoboNet", "RoboNet", "robo_net"),
]

# 按「分类 → 全名」排序，保证同机构聚在一起且全名字典序可读
OXE_SUBSET_ROWS: List[Tuple[str, str, str]] = sorted(_OXE_RAW_ROWS, key=lambda r: (r[0].lower(), r[1].lower()))

# 仅 config 列表（与上表一致，顺序为分类排序后）
OXE_SUBSET_CONFIGS: List[str] = [cfg for _, _, cfg in OXE_SUBSET_ROWS]


def _load_oxe_md_dataset_mapping() -> Dict[str, str]:
    """
    从仓库根目录的 OXE.md 中读取对照表：
    「物理目录名称 (GCS Folder)」→「网站呈现 Dataset 名称（截图对应列）」。
    若文件缺失或解析失败，则返回空字典。
    """
    try:
        root = Path(__file__).resolve().parent.parent
        md_path = root / "OXE.md"
        if not md_path.exists():
            return {}
        text = md_path.read_text(encoding="utf-8", errors="ignore")
        lines = [ln.strip() for ln in text.splitlines()]
        mapping: Dict[str, str] = {}
        for ln in lines:
            # 只处理 Markdown 表格行："| a | b | c | ..."
            if not ln.startswith("|") or "GCS Folder" in ln or "Dataset 名称" in ln:
                continue
            parts = [p.strip() for p in ln.split("|")]
            # 索引：0 空，1 网站呈现 Dataset 名称，2 物理目录名称 (GCS Folder)，3 v1.0 数据集名称 (TFDS/代码名)
            if len(parts) < 5:
                continue
            gcs_folder = parts[2].strip("`").strip()
            website_ds_name = parts[1].replace("`", "").strip()
            # `**xxx**` 这种加粗标记只去掉首尾的 *
            website_ds_name = website_ds_name.strip("*").strip()
            if gcs_folder and website_ds_name:
                mapping[gcs_folder] = website_ds_name
        return mapping
    except Exception:
        return {}


_OXE_MD_MAPPING: Dict[str, str] = _load_oxe_md_dataset_mapping()


def oxe_website_name_for_config(config_name: str) -> str:
    """给定 OXE 子集的 HF config（通常也等价于 GCS Folder/registered_name），返回 OXE.md 的“网站呈现 Dataset 名称”。"""
    cfg = (config_name or "").strip()
    if not cfg:
        return cfg
    return _OXE_MD_MAPPING.get(cfg, cfg)


def oxe_dropdown_choices() -> List[Tuple[str, str]]:
    """
    Gradio Dropdown 用：(展示标签, config)。
    标签格式优先对齐 OXE.md 中的「网站呈现 Dataset 名称」列：
    「Dataset(网站呈现) | 分类 | config」，便于与截图对照。
    """
    out: List[Tuple[str, str]] = []
    for cat, full_name, cfg in OXE_SUBSET_ROWS:
        ds = _OXE_MD_MAPPING.get(cfg, cfg)
        label = f"{ds}  |  {cat}  |  `{cfg}`"
        out.append((label, cfg))
    return out


def oxe_gsutil_script_for_configs(
    configs: Sequence[str],
    dest_dir: str,
    *,
    use_alt_bucket: bool = False,
) -> str:
    """
    生成与官方文档一致的 `gsutil -m cp -r` 命令（每子集一行）。
    `dataset_name` 与 TFDS / HF config 名称通常一致；若某前缀下无对象，请查官方 Sheet 或尝试备选桶。
    """
    from pathlib import Path

    base = OXE_GCS_URI_PREFIX_ALT.strip() if use_alt_bucket else OXE_GCS_URI_PREFIX
    raw_dest = (dest_dir or "").strip() or "~/tensorflow_datasets"
    # 展开 ~ 便于用户直接复制到 shell（仅作展示优化）
    try:
        dest_expanded = str(Path(raw_dest).expanduser())
    except Exception:
        dest_expanded = raw_dest

    lines: List[str] = [
        "# Open X-Embodiment — 官方常用：gsutil 从 GCS 递归拷贝（需安装 Google Cloud SDK 并完成鉴权）",
        f"# 文档与说明：{OXE_OFFICIAL_GITHUB}",
        f"# 当前 GCS 前缀：{base}/<dataset_name>",
        "# 下方每条对应一个子目录；与 TensorFlow Datasets / 官方 Colab 中的 dataset 名一致时可直接使用。",
        "",
    ]
    cleaned = [str(c).strip() for c in configs if str(c).strip()]
    if not cleaned:
        lines.append("# （未选择子集：请先在多选框中选择 config）")
        return "\n".join(lines)

    for name in cleaned:
        src = f"{base}/{name}"
        lines.append(f'gsutil -m cp -r "{src}" "{dest_expanded}/"')
    return "\n".join(lines)


def oxe_hf_url_for_config(config_name: str) -> str:
    """生成入队用的 HF 数据集 URL，下载器从 query 中读取 config。"""
    from urllib.parse import urlencode

    base = OXE_HF_PAGE_URL
    q = urlencode({"config": (config_name or "").strip()})
    return f"{base}?{q}"
