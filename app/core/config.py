from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """환경 변수(.env)에서 읽어오는 설정. Spring의 application.yml 역할."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "local"
    api_prefix: str = "/api/v1"
    cors_origins: str = "http://localhost:3000,http://localhost:5173"
    cookie_secure: bool = False

    workspace_max_storage_bytes: int = 500 * 1024 * 1024  # 500MB
    workspace_max_tracks: int = 50
    upload_max_bytes: int = 50 * 1024 * 1024  # 50MB
    track_max_duration_ms: int = 300_000  # 5분

    database_url: str = "postgresql+psycopg://capstone:capstone@localhost:5432/capstone"
    redis_url: str = "redis://localhost:6379/0"
    # 작업 등록 시 Redis 연결 제한. 끊겨 있으면 약 (재시도 + 1) × 연결 제한 초 안에
    # 503 JOB_ENQUEUE_FAILED로 끝낸다 (기본값 약 10초, 연결 거부면 더 빠름)
    celery_connect_timeout_sec: float = 3.0
    celery_publish_max_retries: int = 2

    s3_endpoint_url: str = "http://localhost:8333"
    s3_public_endpoint_url: str = "http://localhost:8333"
    s3_access_key: str = "capstone"
    s3_secret_key: str = "capstone-secret"
    s3_bucket: str = "capstone"
    s3_region: str = "us-east-1"
    s3_presigned_expires_seconds: int = 900

    # AI 파이프라인 (env: AI_*). 모델 이름·임계값은 코드에 하드코딩하지 않고 여기서 읽는다.
    ai_config_version: str = "2026-12-13.1"  # 결과 재현용. 모델·임계값을 바꾸면 함께 올린다
    ai_separation_model: str = "BS-Roformer-SW.ckpt"
    ai_separation_fallback: str = "htdemucs_6s"
    ai_transcription_weights: str = "icassp2022-onnx"  # basic-pitch. 미세조정 시 ft-YYYYMMDD
    ai_beat_model: str = "final0"
    ai_onset_threshold: float = 0.5
    ai_frame_threshold: float = 0.3
    ai_low_confidence: float = 0.4
    ai_min_note_confidence: float = 0.25  # 이 미만 극저신뢰 유령음은 후처리에서 제거
    ai_ghost_note_max_ms: float = 150.0  # 이 길이 미만 + low_confidence 미만 단발 잡음 제거
    ai_min_onset_confidence: float = 0.20  # low_confidence이면서 onset도 이 미만인 잔향/블리드 제거
    ai_harmonic_window_ms: float = 50.0  # 동시 배음(+12/+19/+24) 억제 시간 창
    ai_harmonic_confidence_ratio: float = 0.75  # 기음 대비 배음 신뢰도 비율 상한
    ai_input_peak_dbfs: float = -1.0  # 전사 입력 임시 피크 정규화 목표 (저장본 미수정)
    ai_input_target_rms_dbfs: float = -16.0  # 전사 입력 활성 RMS 목표 (약한 피킹 보강)
    ai_input_norm_min_dbfs: float = -45.0  # 이 미만 무음/극저음 구간은 증폭 제외
    ai_input_norm_max_gain_db: float = 18.0  # 과도한 잡음 증폭 방지 게인 상한
    ai_input_percussive_mix: float = 0.35  # HPSS 타악 성분 잔류 비율 (어택 보존 + 잡음 억제)
    ai_note_energy_abs_floor_dbfs: float = -45.0  # 이 미만 극저음 구간의 가짜 음표 제거
    ai_note_energy_min_rel_db: float = -14.0  # 활성 연주 P90 대비 이 미만 조용한 구간 제거
    ai_note_energy_soft_rel_db: float = -10.0  # 이 미만 구간에서 저신뢰·약한 onset 음표 제거
    ai_note_pitch_min_rel_db: float = -16.0  # 해당 음높이 CQT 대역 에너지 상대 하한 (저음 위 고역 블리드 억제)
    ai_note_min_repick_ioi_ms: float = 70.0  # 동일 음 물리적 최소 재피킹 간격 (초단기 이중 트리거 병합)
    ai_chord_min_confidence: float = 0.60  # 이 이상 확신된 코드 구간에서만 코드 외 블리드 억제
    ai_chord_filter_max_confidence: float = 0.48  # 약한 코드 외 잡음 억제 신뢰도 상한
    # 음 인식 후처리 (basic-pitch). 주파수 범위는 표준 튜닝 최저음 근처부터 1현 24프렛 근처까지
    ai_min_note_length_ms: float = 58.0
    ai_min_frequency_hz: float = 80.0
    ai_max_frequency_hz: float = 1320.0
    ai_note_merge_gap_ms: int = 30  # 같은 음높이가 이 간격 이내로 끊겼다 이어지면 합친다
    ai_separation_rms_db: float = 30.0
    # 타브 운지 Viterbi 비용 가중치. env는 JSON: AI_TAB_WEIGHTS='{"span": 1.0, ...}'
    ai_tab_weights: dict[str, float] = {"span": 1.0, "pos": 0.1, "move": 0.5, "strskip": 0.3}
    ai_tab_chord_voicing_bonus: float = 1.8  # 표준 기타 코드/파워코드/옥타브 보이싱 보너스
    ai_tab_max_fret: int = 22
    ai_tab_span_limit: int = 4  # 이 프렛 범위를 넘는 만큼 span 벌점을 더한다
    ai_tab_span_penalty: float = 100.0
    ai_tab_max_states: int = 50  # 시점당 남기는 손 모양 후보 수 (비용 낮은 순)
    # 연주 가능성 검사: 한 시점의 프렛 범위 상한, 16분음표 안의 손 위치 이동 한계
    ai_playable_max_span: int = 5
    ai_playable_max_move: int = 7
    ai_model_cache_dir: str = "/models"

    # 분리·처리(JOB). 제한 시간은 D12 확정 전 초기값
    ai_preprocess_timeout_sec: int = 60
    ai_separation_timeout_sec: int = 600
    ai_preprocess_padding_ms: int = 500  # 구간 앞뒤 여유. 분리 후 잘라낸다
    ai_sample_rate: int = 44100
    ai_silence_dbfs: float = -50.0  # 이보다 작으면 무음
    ai_separation_min_active_ratio: float = 0.1  # 소리 나는 구간이 이 비율 미만이면 needs_review
    # 이 시간 넘게 queued로 남은 작업은 등록이 유실된 것으로 보고 실패 처리한다 (재시도 가능)
    ai_job_queued_stale_sec: int = 1800

    # 연주 비교(CMP). 제한 시간은 D12·D16 확정 전 초기값
    ai_align_timeout_sec: int = 120
    ai_compare_transcription_timeout_sec: int = 300
    ai_compare_timeout_sec: int = 60
    # 연주 비교 판정 기준. D16 확정 전 초기값 (AI 설계서 11장)
    ai_compare_min_length_ratio: float = 0.5  # 내 연주가 구간의 이 비율 미만이면 다시 녹음
    ai_compare_max_length_ratio: float = 2.0
    ai_compare_min_active_ratio: float = 0.2  # 소리 나는 부분이 이 비율 미만이면 다시 녹음
    ai_compare_min_note_ratio: float = 0.5  # 인식 음 수가 기준의 이 비율 미만이면 다시 녹음
    ai_compare_slow_slope: float = 1.1  # DTW 평균 기울기가 이 이상이면 전체적으로 느림
    # 기울기가 이 배 밖이면 비교할 수 없음. 절반 속도 연습까지 비교한다 (길이 검사 0.5~2배와 같음)
    ai_compare_max_tempo_ratio: float = 2.0
    ai_compare_match_window_ms: int = 150  # 정렬한 위치에서 이 범위 안의 음을 같은 음으로 본다
    ai_compare_timing_ms: int = 100  # 평균 빠르기를 뺀 어긋남이 이보다 크면 타이밍 차이
    ai_compare_min_match_rate: float = 0.3  # 짝을 찾은 기준 음이 이 비율 미만이면 비교할 수 없음
    ai_compare_region_merge_ms: int = 300  # 같은 종류 구간이 이 간격 이내면 하나로 합친다
    # 두 음 confidence 평균이 이 값 미만이면 판단 보류.
    # 분리 음원은 신뢰도가 낮게 나와 타브(0.4)보다 낮춘다
    ai_compare_low_confidence: float = 0.3
    # 기준 음 중 low_confidence(ai_low_confidence 미만) 비율이 이 이상이면 비교할 수 없음
    ai_compare_max_low_confidence_ratio: float = 0.5

    # 타브(TAB). 제한 시간은 D12 확정 전 초기값
    ai_tab_transcription_timeout_sec: int = 300
    ai_rhythm_timeout_sec: int = 120
    ai_tab_build_timeout_sec: int = 60
    ai_low_confidence_ratio: float = 0.5  # 이 비율 이상이 low_confidence면 needs_review

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
