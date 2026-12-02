import datetime
import logging
import threading
import time

import pytest

import processing
from main import run_with_api

REC_ID = 1
# upper bound for anything we wait on, docker startup/pulls can be slow in CI
WAIT_TIMEOUT = 300


def wait_for(condition, timeout=WAIT_TIMEOUT, interval=0.1, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(interval)
    raise TimeoutError(f"Timed out after {timeout}s waiting for {message}")


class RunThread(threading.Thread):
    """Runs run_with_api in a daemon thread and keeps any exception it raises"""

    def __init__(self, api, conf):
        super().__init__(daemon=True)
        self.api = api
        self.conf = conf
        self.error = None

    def run(self):
        try:
            run_with_api(self.api, self.conf, exit_on_finished=True)
        except BaseException as e:
            self.error = e
            raise

    def finish(self, timeout=WAIT_TIMEOUT):
        self.join(timeout)
        assert not self.is_alive(), f"run_with_api did not finish within {timeout}s"
        if self.error is not None:
            raise self.error


def test_docker_pool():
    conf = processing.Config.load("./tests/processing_test.yaml")
    jobs = {
        "thermalRaw": {
            "trackAndAnalyse": [get_thermal_rec(), get_thermal_rec(), get_thermal_rec()]
        }
    }
    api = TestAPI(jobs)
    logging.info("Running with jobs %s config %s", jobs, conf)
    run_with_api(api, conf, exit_on_finished=True)
    assert len(api.finished) == 3, "Finished should have 3 entries"


def test_failed_mime_type():
    conf = processing.Config.load("./tests/processing_test.yaml")
    test_rec = get_audio_rec()
    test_rec["recording"]["rawMimeType"] = "m4p"
    jobs = {"audio": {"analyse": [test_rec]}}
    api = TestAPI(jobs)
    logging.info("Running with jobs %s config %s", jobs, conf)
    run_with_api(api, conf, exit_on_finished=True)
    assert (
        len(api.finished) == 0
    ), "Finished should have no entries as mime type is unsupported"


def test_duplicate_recordings():
    # 2 recordings with the same recording id will cause the first to be cancelled and second completed
    conf = processing.Config.load("./tests/processing_test.yaml")
    test_rec = get_thermal_rec()
    test_rec_2 = get_thermal_rec()
    test_rec_2["recording"]["id"] = test_rec["recording"]["id"]
    jobs = {"thermalRaw": {"trackAndAnalyse": [test_rec, test_rec_2]}}
    api = TestAPI(jobs)
    logging.info("Running with jobs %s config %s", jobs, conf)
    run_with_api(api, conf, exit_on_finished=True)
    assert (
        len(api.finished) == 1
    ), "Finished should have 1 entry (first job cancelled, second job finished)"
    assert api.finished[0]["success"], "Job should of suceeded"


@pytest.mark.integration
def test_normal_operation():
    # 1 audio and 2 thermal recordings, with 1 audio worker and 1 thermal worker.
    # audio and one thermal run straight away, the second thermal has to wait
    # until one of them finishes (audio has no spare worker to lend)
    # uses the real classifier/audio-analysis docker images
    conf = processing.Config.load("./tests/processing_test_docker_images.yaml")
    jobs = {
        "thermalRaw": {"trackAndAnalyse": [get_thermal_rec(), get_thermal_rec()]},
        "audio": {"analyse": [get_audio_rec()]},
    }
    api = TestAPI(jobs)
    logging.info("Running with jobs %s config %s", jobs, conf)
    run_with_api(api, conf, exit_on_finished=True)

    assert len(api.finished) == 3, "Finished should have 3 entries"
    assert all(f["success"] for f in api.finished), "Jobs should of suceeded"
    assert api.event_index("start", "audio") is not None, "audio should be scheduled"
    second_thermal = api.event_index("start", "thermalRaw", nth=1)
    first_done = api.event_index("done")
    assert (
        second_thermal > first_done
    ), "second thermal should only run after a worker is free"


def test_balancing():
    # 3 thermal recordings and no audio, with 1 worker for audio and 2 for thermal
    # allows all thermals to run by borrowing audio's worker.
    # audio recording added afterwards waits for a thermal rec to finish
    conf = processing.Config.load("./tests/processing_test.yaml")
    jobs = {
        "thermalRaw": {
            "trackAndAnalyse": [
                get_thermal_rec(),
                get_thermal_rec(),
                get_thermal_rec(),
            ],
        },
    }
    api = TestAPI(jobs)
    t = RunThread(api, conf)
    t.start()
    try:
        wait_for(
            lambda: len(api.jobs["thermalRaw"]["trackAndAnalyse"]) == 0
            or not t.is_alive(),
            message="thermal jobs to be scheduled",
        )
        assert t.is_alive(), "run_with_api exited before scheduling thermal jobs"
        # only add audio once thermals have taken every worker
        jobs["audio"] = {"analyse": [get_audio_rec()]}
    finally:
        t.finish()

    assert len(api.finished) == 4, "Finished should have 4 entries"
    assert all(f["success"] for f in api.finished), "Jobs should of suceeded"
    third_thermal = api.event_index("start", "thermalRaw", nth=2)
    first_done = api.event_index("done")
    assert third_thermal < first_done, "thermal worker should use audio worker slot"
    audio_start = api.event_index("start", "audio")
    assert (
        audio_start > first_done
    ), "audio worker that got added later has to wait for a slot"


def get_thermal_rec():
    global REC_ID
    test_rec = {
        "recording": {
            "id": REC_ID,
            "type": "thermal",
            "jobKey": 2,
            "DeviceId": 1,
            "recordingDateTime": datetime.datetime.now().isoformat(),
            "processingState": "trackAndAnalyse",
        },
        "rawJWT": "./tests/test.cptv",
    }
    REC_ID += 1
    return test_rec


def get_audio_rec():
    global REC_ID
    test_audio_1 = {
        "recording": {
            "id": REC_ID,
            "type": "audio",
            "jobKey": 2,
            "DeviceId": 1,
            "recordingDateTime": datetime.datetime.now().isoformat(),
            "rawMimeType": "audio/mp4",
            "processingState": "analyse",
        },
        "rawJWT": "./tests/test.m4a",
    }
    REC_ID += 1
    return test_audio_1


import shutil
import json


class TestAPI:

    __test__ = False
    id_ = 0
    ALGORITHM = 1
    TRUNCATE_OVER = 100

    def __init__(self, jobs):
        self.jobs = jobs
        self.finished = []
        self.started = False
        # ordered log of ("start", type, id) / ("done", id) / ("failed", id)
        # so tests can check scheduling order without relying on timing
        self.events = []

    def next_job(self, recording_type, states):
        self.started = True
        jobs = self.jobs.get(recording_type)
        if jobs is None:
            return None

        jobs = jobs.get(states[0])
        if jobs is None or len(jobs) == 0:
            return None
        job = jobs.pop()
        self.events.append(("start", recording_type, job["recording"]["id"]))
        return job

    def event_index(self, kind, recording_type=None, nth=0):
        """Index in events of the nth event of kind (and recording_type for starts)"""
        count = 0
        for i, event in enumerate(self.events):
            if event[0] != kind:
                continue
            if recording_type is not None and event[1] != recording_type:
                continue
            if count == nth:
                return i
            count += 1
        return None

    def new_id(self):
        TestAPI.id_ += 1
        return TestAPI.id_

    def report_failed(self, rec_id, job_key):
        self.events.append(("failed", rec_id))
        logging.warning("TestAPI Recording %s failed", rec_id)

    def report_done(self, recording, newKey=None, newMimeType=None, metadata=None):
        if not metadata:
            metadata = {}
        if newMimeType:
            metadata["fileMimeType"] = newMimeType

        params = {
            "jobKey": recording["jobKey"],
            "id": recording["id"],
            "success": True,
            "complete": True,
            "result": json.dumps({"fieldUpdates": metadata}),
        }
        if newKey:
            params["newProcessedFileKey"] = newKey
        logging.debug("TestAPI report_done %s", str(params)[: TestAPI.TRUNCATE_OVER])
        self.events.append(("done", recording["id"]))
        self.finished.append(params)

    def tag_recording(self, recording, label, metadata):
        tag = metadata.copy()
        tag["automatic"] = True

        # Convert "false positive" to API representation.
        if not "event" in metadata:
            tag["event"] = "just wandering about"
            tag["animal"] = label
        data = {"recordingId": recording["id"], "tag": json.dumps(tag)}
        logging.debug("TestAPI tag_recording  %s", str(data)[: TestAPI.TRUNCATE_OVER])

    def get_algorithm_id(self, algorithm):
        post_data = {"algorithm": json.dumps(algorithm)}
        logging.debug(
            "TestAPI get_algorithm_id  %s", str(post_data)[: TestAPI.TRUNCATE_OVER]
        )
        return TestAPI.ALGORITHM

    def add_track(self, recording, track, algorithm_id):
        post_data = {"data": json.dumps(track.post_data()), "algorithmId": algorithm_id}
        track_id = self.new_id()
        logging.debug(
            "TestAPI add_track (%s)  %s",
            track_id,
            str(post_data)[: TestAPI.TRUNCATE_OVER],
        )
        return track_id

    def add_tracks(self, recording, tracks, algorithm_id):
        post_data = {"data": json.dumps(tracks), "algorithmId": algorithm_id}
        track_ids = []
        for track in tracks:
            track_ids.append(self.new_id())
        logging.debug(
            "TestAPI add_tracks (%s)  %s",
            track_ids,
            str(post_data)[: TestAPI.TRUNCATE_OVER],
        )
        return track_ids

    def add_track_tag(self, recording, track_id, prediction, data=""):
        url = "/{}/tracks/{}/tags".format(recording["id"], track_id)

        post_data = {
            "what": prediction.tag,
            "confidence": prediction.confidence,
            "data": json.dumps(data),
        }
        track_tag_id = self.new_id()
        logging.debug(
            "TestAPI add_track_tag (%s) %s,  %s",
            track_tag_id,
            url,
            str(post_data)[: TestAPI.TRUNCATE_OVER],
        )
        return track_tag_id

    def get_rat_threshold(self, deviceId, atTime=None):
        url = f"/ratthresh/{deviceId}"
        if atTime is not None:
            url = f"{url}?at-time={atTime}"

        logging.debug(
            "TestAPI get_rat_threshold (%s) %s",
            deviceId,
            url,
        )
        return None

    def download_file(self, jwtKey, filename):
        shutil.copyfile(jwtKey, filename)
        return
