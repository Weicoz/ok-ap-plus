from __future__ import annotations

_PATCH_INSTALLED = False


def install_startup_patches():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from src.core.i18n import ensure_mo_compiled
    from src.patches.cascade_dropdown_patch import install_cascade_dropdown_patch
    from src.patches.child_session_patch import install_child_session_patch
    from src.patches.key_mapping_settings_patch import install_key_mapping_settings_patch
    from src.patches.launch_dx11_patch import install_launch_dx11_patch
    from src.patches.manual_screenshot_patch import install_manual_screenshot_patch
    from src.patches.no_frame_task_patch import install_no_frame_task_patch
    from src.patches.null_stream_logging_patch import install_null_stream_logging_patch
    from src.patches.ocr_text_fix_patch import install_ocr_text_fix_patch
    from src.patches.overlay_blur_persist_patch import install_overlay_blur_persist_patch
    from src.patches.paused_frame_access_patch import install_paused_frame_access_patch
    from src.patches.screenshot_sidecar_patch import install_screenshot_sidecar_patch
    from src.patches.start_controller_connected_patch import install_start_controller_connected_patch
    from src.patches.start_login_page_patch import install_start_login_page_patch
    from src.patches.task_config_lock_patch import install_task_config_lock_patch
    from src.patches.task_login_patch import install_task_login_patch
    from src.patches.transient_overlay_patch import install_transient_overlay_patch
    from src.patches.trigger_suspension_patch import install_trigger_suspension_patch

    ensure_mo_compiled()
    install_cascade_dropdown_patch()
    install_child_session_patch()
    install_key_mapping_settings_patch()
    install_manual_screenshot_patch()
    install_no_frame_task_patch()
    install_null_stream_logging_patch()
    install_ocr_text_fix_patch()
    install_overlay_blur_persist_patch()
    install_paused_frame_access_patch()
    install_screenshot_sidecar_patch()
    install_start_login_page_patch()
    install_task_config_lock_patch()
    install_task_login_patch()
    install_transient_overlay_patch()
    # 须位于 start_login_page_patch 与 task_login_patch 之后，确保最外层先修正已运行窗口的 connected 状态。
    install_start_controller_connected_patch()
    install_launch_dx11_patch()
    install_trigger_suspension_patch()
    _PATCH_INSTALLED = True
