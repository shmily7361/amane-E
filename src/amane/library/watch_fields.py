"""媒体库配置中需要重建文件监控的字段.

API 与 agent 共用, 避免新增字段时只改一处导致监控继续使用旧配置.
"""

LIBRARY_WATCH_FIELDS = frozenset(
    {
        "automation",
        "ingest",
        "cloud_path",
        "path",
        "recursive",
        "patterns",
        "trailer_pattern",
        "blacklist_patterns",
        "exclude_folder_names",
        "min_file_size",
    }
)
