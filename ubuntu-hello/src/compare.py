# Compare incoming video with known faces
# Running in a local python instance to get around PATH issues

# Import time so we can start timing asap
import time

# Start timing
timings = {
	"st": time.time()
}

# Import required modules
import sys
import os
import signal
import telemetry


def _cleanup_before_error():
	"""Finalize cancellation before reporting an unhandled terminal error."""
	cleanup_fn = globals().get("cleanup")
	if cleanup_fn is not None:
		cleanup_fn()


if __name__ == "__main__":
	telemetry.install("compare", service=sys.argv[2] if len(sys.argv) > 2 else "other",
	                  before_terminal=_cleanup_before_error)
# Set secure umask for all created files/directories (0o077 ensures only owner has access)
os.umask(0o077)

import json
import configparser
import dlib
import cv2
from datetime import timezone, datetime
import atexit
import subprocess
import traceback
import snapshot
import numpy as np
import _thread as thread
import paths_factory
import enroll_capture
from recorders.video_capture import VideoCapture
import i18n
from i18n import _
from notify import AuthNotifier

# Tracked so cleanup can release the camera even on signal abort
video_capture = None

_cleaned_up = False


def install_parent_death_signal(sig=signal.SIGTERM):
	"""Ask the kernel to signal us if the PAM parent exits (Esc/cancel).

	Prevents an orphaned compare from holding the camera on the lock shield
	when gdm-session-worker dies without a clean PAM return.
	"""
	try:
		import ctypes

		libc = ctypes.CDLL("libc.so.6", use_errno=True)
		# PR_SET_PDEATHSIG == 1 on Linux
		return libc.prctl(1, sig) == 0
	except Exception:
		return False

def _recognition_timeout_kind(now, loop_start, scan_start, timeout, acquisition_timeout):
    """Decide whether the compare loop should stop for time.

    Recognition time (*timeout*) starts only after the first usable
    (non-black, non-dark) frame so IR warm-up does not consume the whole
    window. *acquisition_timeout* is a hard cap from loop start when no
    usable frame ever arrives.

    Returns ``None``, ``\"recognition\"``, or ``\"acquisition\"``.
    """
    if scan_start is None:
        if now - loop_start >= acquisition_timeout:
            return "acquisition"
        return None
    if now - scan_start >= timeout:
        return "recognition"
    return None


# Desktop notification for this attempt (best-effort, see notify.py); None
# until the config has been read.
notifier = None


def _notify(event, *args, **kwargs):
	"""Call notifier.<event>(...) if notifications are active; never raise."""
	if notifier is None:
		return
	try:
		getattr(notifier, event)(*args, **kwargs)
	except Exception as err:
		print("Notification failed:", err)


def cleanup():
	"""Release the camera and terminate the auth UI if still running"""
	global video_capture, gtk_proc, _cleaned_up

	if _cleaned_up:
		return
	_cleaned_up = True

	# Release the camera if we opened one (safe if missing/already released)
	if video_capture is not None:
		try:
			video_capture.release()
		except Exception:
			pass
		video_capture = None
		# Brief settle so the next PAM attempt can reopen the V4L device.
		try:
			time.sleep(0.35)
		except Exception:
			pass

	# Exit the auth ui process if there is one
	if "gtk_proc" in globals() and gtk_proc is not None:
		try:
			gtk_proc.terminate()
			try:
				gtk_proc.wait(timeout=1)
			except subprocess.TimeoutExpired:
				gtk_proc.kill()
				gtk_proc.wait(timeout=1)
		except Exception:
			pass


def exit(code=None):
	"""Exit while releasing the camera and closing ubuntu-hello-gtk properly"""
	cleanup()
	if code is not None:
		telemetry.finish_auth(code, globals().get("frames"), globals().get("dark_tries"))

	# Exit compare
	if code is not None:
		sys.exit(code)


def _signal_exit(signum, frame):
	"""Handle SIGTERM/SIGINT: same cleanup as exit, then abort with code 12.

	If cleanup() has already run -- e.g. the main thread already completed
	its own successful/failed exit, or another signal got here first -- this
	is a no-op instead of forcing os._exit(12). Overriding an
	already-decided exit code (e.g. turning a successful 0 into an abort
	12) would be worse than not aborting. This is also the backstop against
	the idle watcher's SIGTERM racing a concurrent natural exit: the
	watcher's own _cleaned_up re-check narrows the window, but this check
	is what makes the remainder of that race harmless.
	"""
	if _cleaned_up:
		return
	_notify("cancelled")
	cleanup()
	telemetry.finish_auth(12)
	os._exit(12)


# Absolute paths: this module runs as root during PAM authentication (see the
# file header note above about PATH), so neither the session-idle probe nor
# the auth overlay may resolve their binaries via an inherited PATH.
BUSCTL_PATH = "/usr/bin/busctl"
GTK_BIN_PATH = "/usr/bin/ubuntu-hello-gtk"


def _display_available():
	"""True when the auth overlay could actually open a window.

	Under PAM the module hands compare.py a minimal environment with no display,
	so the GTK overlay would crash on open (and, with apport, leave a crash
	report on every headless / SSH sudo). The notification card is the UI in
	that case; the overlay is only worth spawning when a display is reachable.
	"""
	return bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))


def _session_idle_hint():
	"""Return True/False for the current login1 session's IdleHint, or None
	if it can't be determined (busctl missing, no session, DBus error, ...).
	"""
	try:
		session_path = subprocess.run(
			[BUSCTL_PATH, "--system", "--", "call", "org.freedesktop.login1", "/org/freedesktop/login1",
			 "org.freedesktop.login1.Manager", "GetSessionByPID", "u", str(os.getpid())],
			capture_output=True, text=True, timeout=2,
		)
		if session_path.returncode != 0:
			return None
		# Output looks like: o "/org/freedesktop/login1/session/_31"
		parts = session_path.stdout.strip().split(None, 1)
		if len(parts) != 2 or parts[0] != "o":
			return None
		path = parts[1].strip().strip('"')

		idle_hint = subprocess.run(
			[BUSCTL_PATH, "--system", "--", "get-property", "org.freedesktop.login1", path,
			 "org.freedesktop.login1.Session", "IdleHint"],
			capture_output=True, text=True, timeout=2,
		)
		if idle_hint.returncode != 0:
			return None
		# Output must be exactly "b true" or "b false" -- anything else
		# (malformed output, an unexpected D-Bus type signature like "s true")
		# is treated as undetermined rather than guessed, since a false
		# positive here would abort a legitimate scan.
		parts = idle_hint.stdout.strip().split()
		if len(parts) != 2 or parts[0] != "b" or parts[1] not in ("true", "false"):
			return None
		return parts[1] == "true"
	except Exception:
		return None


def _watch_session_idle(poll_interval=0.5):
	"""Abort the scan if our login1 session goes idle (Esc at a greeter/lock
	screen falling back to screensaver/idle). Runs on its own daemon thread;
	any failure here (busctl missing, DBus unavailable, parsing error) just
	means this watcher does nothing -- it must never block or interfere with
	the normal auth flow.

	Edge-triggered, not level-triggered: waking a lock screen commonly starts
	a new auth attempt *while* IdleHint is still true from before (it's only
	cleared on successful unlock), so aborting on the first poll would reject
	the normal case. This only aborts on an observed False -> True transition
	during this attempt, requiring at least one "not idle" reading first.

	Also does not touch the camera/GTK subprocess directly: cleanup() runs on
	the main thread, which may concurrently be reading from video_capture or
	writing to gtk_proc's stdin. Instead this sends the process SIGTERM,
	which Python always delivers to the main thread's registered handler
	(_signal_exit), so cleanup happens exactly like an external cancel.
	"""
	consecutive_failures = 0
	seen_not_idle = False
	try:
		while not _cleaned_up:
			idle = _session_idle_hint()
			if idle is None:
				consecutive_failures += 1
				# Give up after a few consecutive failures rather than a
				# single one (avoid bailing out on a transient DBus hiccup),
				# but still stop eventually if this greeter/login manager or
				# platform genuinely doesn't expose session idle state.
				if consecutive_failures >= 3:
					return
				time.sleep(poll_interval)
				continue
			consecutive_failures = 0
			if idle:
				# Re-check _cleaned_up right before firing: _session_idle_hint()
				# can block for a couple of seconds (two busctl calls), long
				# enough for the main thread to have independently finished a
				# successful/failed exit via cleanup() in the meantime. Do not
				# signal a process that has already decided its own exit code
				# -- _signal_exit() is the authoritative backstop for the
				# remaining (much narrower) race, but avoiding the signal
				# entirely here is strictly better.
				if seen_not_idle and not _cleaned_up:
					os.kill(os.getpid(), signal.SIGTERM)
					return
				# Already idle when this attempt started -- not a
				# transition, so not our signal to abort. Keep watching for
				# an actual False -> True transition instead.
			else:
				seen_not_idle = True
			time.sleep(poll_interval)
	except Exception:
		pass


def init_detector(lock):
	"""Start face detector, encoder and predictor in a new thread.

	The caller signals on *lock*, so the release has to happen on every path. It
	used to happen only on success and on the missing-data-file branch: if any of
	the dlib constructors raised -- a truncated model file, out of memory -- the
	thread died with the lock still held and the main thread blocked on it forever,
	having already opened the camera. The PAM caller then waited indefinitely for a
	login that could never finish. `exit()` cannot be used from here either: raising
	SystemExit on a helper thread only ends that thread, so the failure is recorded
	and the main thread decides.
	"""
	global face_detector, pose_predictor, face_encoder, detector_error

	try:
		# Test if at lest 1 of the data files is there and abort if it's not
		if not os.path.isfile(paths_factory.shape_predictor_5_face_landmarks_path()):
			print(_("Data files have not been downloaded, please run the following commands:"))
			print("\n\tcd " + str(paths_factory.dlib_data_dir_path()))
			print("\tsudo ./install.sh\n")
			detector_error = "data files missing"
			return

		# Use the CNN detector if enabled
		if use_cnn:
			face_detector = dlib.cnn_face_detection_model_v1(paths_factory.mmod_human_face_detector_path())
		else:
			face_detector = dlib.get_frontal_face_detector()

		# Start the others regardless
		pose_predictor = dlib.shape_predictor(paths_factory.shape_predictor_5_face_landmarks_path())
		face_encoder = dlib.face_recognition_model_v1(paths_factory.dlib_face_recognition_resnet_model_v1_path())

		# Note the time it took to initialize detectors
		timings["ll"] = time.time() - timings["ll"]
	except Exception as err:
		traceback.print_exc()
		telemetry.capture_exception(err)
		detector_error = str(err) or err.__class__.__name__
	finally:
		lock.release()


def make_snapshot(type):
	"""Generate snapshot after detection"""
	scan_anchor = timings.get("fr") or timings.get("loop") or time.time()
	scan_elapsed = max(time.time() - scan_anchor, 0.001)
	snapshot.generate(snapframes, [
		type + _(" LOGIN"),
		_("Date: ") + datetime.now(timezone.utc).strftime("%Y/%m/%d %H:%M:%S UTC"),
		_("Scan time: ") + str(round(scan_elapsed, 2)) + "s",
		_("Frames: ") + str(frames) + " (" + str(round(frames / scan_elapsed, 2)) + "FPS)",
		_("Hostname: ") + os.uname().nodename,
		_("Best certainty value: ") + str(round(lowest_certainty * 10, 1))
	])


def send_to_ui(type, message):
	"""Send message to the auth ui"""
	global gtk_proc

	# Only execute of the process started
	if "gtk_proc" in globals():
		# Format message so the ui can parse it
		message = type + "=" + message + " \n"

		# Try to send the message to the auth ui, but it's okay if that fails
		try:
			if gtk_proc.poll() is None: # Make sure the gtk_proc is still running before write into the pipe
				gtk_proc.stdin.write(bytearray(message.encode("utf-8")))
				gtk_proc.stdin.flush()
		except IOError:
			pass


if __name__ == "__main__":
	# Die with the PAM parent if Esc/cancel kills the greeter worker mid-auth.
	install_parent_death_signal()

	# Make sure we were given an username to test against
	if len(sys.argv) < 2:
		exit(12)

	# The username of the user being authenticated
	user = sys.argv[1]
	# Optional: the PAM service that asked (sudo, polkit-1, gdm-password, ...),
	# forwarded by the PAM module so the notification can say what is being
	# authenticated. Dry runs (`compare.py <user>`) leave it empty.
	pam_service = sys.argv[2] if len(sys.argv) > 2 else ""

	# Validate username format to prevent path traversal or malicious inputs
	import re
	if not re.match(r"^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*\$?$", user):
		print("Invalid username format")
		exit(12)

	# Speak the target user's language: PAM forwards the session locale in the
	# environment, and the user's Settings preference (preferences.ini) wins
	# over it, exactly as for the CLI / GTK.
	os.environ["UH_TARGET_USER"] = user
	try:
		i18n.reload_from_preferences()
	except Exception:
		pass
	# The model file contents
	models = []
	# Encoded face models
	encodings = []
	# Amount of ignored 100% black frames
	black_tries = 0
	# Amount of ignored dark frames
	dark_tries = 0
	# Total amount of frames captured
	frames = 0
	# Captured frames for snapshot capture
	snapframes = []
	# Tracks the lowest certainty value in the loop
	lowest_certainty = 10
	# Frames whose best match already fell inside the threshold. One frame under
	# the bar is a weak signal: a scan produces dozens of independent looks, so
	# the frame that decides authentication is the *minimum* of many draws, and a
	# single blurred or oddly lit outlier can carry a stranger through. Demanding
	# several agreeing frames removes that outlier without moving the threshold.
	confirmations_seen = 0
	# Face recognition/detection instances
	face_detector = None
	pose_predictor = None
	face_encoder = None
	# Set by init_detector when it cannot load the models; see the check after the lock.
	detector_error = None

	# Read config from disk first so the notifier exists for every exit path,
	# including "no face model" below.
	# Read config from disk (restore the packaged default if apt reinstall
	# left /etc/ubuntu-hello/config.ini missing).
	from config_ensure import ensure_system_config
	try:
		ensure_system_config()
	except OSError as err:
		print("Failed to restore /etc/ubuntu-hello/config.ini:", err)
		exit(12)
	config = configparser.ConfigParser()
	config.read(paths_factory.config_file_path())

	# Get all config values needed
	use_cnn = config.getboolean("core", "use_cnn", fallback=False)
	timeout = config.getint("video", "timeout", fallback=8)
	dark_threshold = config.getfloat("video", "dark_threshold", fallback=50.0)
	video_certainty = config.getfloat("video", "certainty", fallback=3.5) / 10
	# Separate frames that must agree before a match is trusted. 1 is the
	# historical single-frame behaviour and stays the fallback for configs
	# written before this key existed; the Secure level ships 3.
	video_confirmations = max(1, config.getint("video", "confirmations", fallback=1))
	end_report = config.getboolean("debug", "end_report", fallback=False)
	save_failed = config.getboolean("snapshots", "save_failed", fallback=False)
	save_successful = config.getboolean("snapshots", "save_successful", fallback=False)
	gtk_stdout = config.getboolean("debug", "gtk_stdout", fallback=False)
	rotate = config.getint("video", "rotate", fallback=0)

	# Desktop notification card for this attempt: created now (in progress),
	# then updated in place with the result and the numbers behind it.
	notifier = AuthNotifier(
		user,
		service=pam_service,
		enabled=config.getboolean("notifications", "enabled", fallback=True),
		details=config.getboolean("notifications", "details", fallback=False),
		sound=config.getboolean("notifications", "sound", fallback=True),
		success_linger=config.getfloat("notifications", "success_linger", fallback=3.0),
	)
	if notifier.disabled_reason and end_report:
		print("Notifications off:", notifier.disabled_reason)

	# Try to load the face model from the models folder
	try:
		models = json.load(open(paths_factory.user_model_path(user)))
		encodings, model_owner = enroll_capture.flatten_models(models)
	except FileNotFoundError:
		_notify("no_model")
		exit(10)

	# Check if the file contains a model
	if len(models) < 1:
		_notify("no_model")
		exit(10)


	# Send the gtk output to the terminal if enabled in the config
	gtk_pipe = sys.stdout if gtk_stdout else subprocess.DEVNULL

	# Start the auth ui, register it to be always be closed on exit. Only when a
	# display is actually reachable: under PAM the module hands us a minimal
	# environment with no DISPLAY/WAYLAND_DISPLAY (the notification card is the
	# UI there), and spawning the GTK overlay anyway made it crash with no
	# display -- on a headless server or an SSH sudo that left an apport crash
	# report behind on every attempt. Left undefined otherwise, exactly like the
	# missing-binary case; the `"gtk_proc" in globals()` guards handle its
	# absence and the challenge prompt still reaches the notification card.
	if _display_available():
		try:
			gtk_proc = subprocess.Popen([GTK_BIN_PATH, "--start-auth-ui"], stdin=subprocess.PIPE, stdout=gtk_pipe, stderr=gtk_pipe)
			atexit.register(exit)
		except FileNotFoundError:
			pass

	# Ensure SIGTERM/SIGINT release the camera and tear down GTK (atexit does not run on SIGTERM)
	signal.signal(signal.SIGTERM, _signal_exit)
	signal.signal(signal.SIGINT, _signal_exit)

	# Abort if the greeter/lock session goes idle mid-scan (e.g. Esc falling
	# back to screensaver) -- see AGENTS.md lifecycle notes: this watches our
	# own session's state and decides to bail out on its own, it does not
	# touch PAM-level password watching or the workaround= hard rule.
	if config.getboolean("core", "abort_on_session_idle", fallback=True):
		import threading
		threading.Thread(target=_watch_session_idle, daemon=True).start()

	# Write to the stdin to redraw ui
	send_to_ui("M", _("Starting up..."))

	# Save the time needed to start the script
	timings["in"] = time.time() - timings["st"]

	# Import face recognition, takes some time
	timings["ll"] = time.time()

	# Start threading and wait for init to finish
	lock = thread.allocate_lock()
	lock.acquire()
	thread.start_new_thread(init_detector, (lock, ))

	# Start video capture on the IR camera
	timings["ic"] = time.time()

	try:
		video_capture = VideoCapture(config)
	except SystemExit as camera_exit:
		cleanup()
		telemetry.finish_auth(camera_exit.code)
		raise

	# Read exposure from config to use in the main loop
	exposure = config.getint("video", "exposure", fallback=-1)

	# Note the time it took to open the camera
	timings["ic"] = time.time() - timings["ic"]

	# wait for thread to finish
	lock.acquire()
	lock.release()
	del lock

	# The detector thread cannot exit the process, so its failure is handled here.
	# Carrying on would call None(frame) on the first frame with the camera held.
	if detector_error is not None or face_detector is None or pose_predictor is None or face_encoder is None:
		print(_("Face recognition could not start: {}").format(detector_error or "detector unavailable"))
		exit(1)

	# Fetch the max frame height
	max_height = config.getfloat("video", "max_height", fallback=320.0)

	# Get the height of the image (which would be the width if screen is portrait oriented)
	height = video_capture.internal.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1
	if rotate == 2:
		height = video_capture.internal.get(cv2.CAP_PROP_FRAME_WIDTH) or 1
	# Calculate the amount the image has to shrink
	scaling_factor = (max_height / height) or 1

	# Fetch config settings out of the loop
	timeout = config.getint("video", "timeout", fallback=8)
	# Extra wall time to wait for the first usable frame (IR warm-up). Negative
	# means derive from timeout so dark/black frames do not burn the scan window.
	acquisition_timeout = config.getfloat("video", "acquisition_timeout", fallback=-1.0)
	if acquisition_timeout < 0:
		acquisition_timeout = max(float(timeout) * 2.0, float(timeout) + 6.0)
	dark_threshold = config.getfloat("video", "dark_threshold", fallback=60)
	end_report = config.getboolean("debug", "end_report", fallback=False)

	# Initiate histogram equalization
	clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))

	_notify(
		"start",
		device=config.get("video", "device_path", fallback=None),
		resolution="%dx%d" % (round(video_capture.internal.get(cv2.CAP_PROP_FRAME_WIDTH) or 0), round(height)),
		threshold="%.2f" % (video_certainty * 10),
		timeout="%ds" % timeout,
		max_seconds=float(timeout) + float(acquisition_timeout),
	)

	# Let the ui know that we're ready
	send_to_ui("M", _("Identifying you..."))

	# Start the read loop. Recognition timeout starts on the first usable frame.
	frames = 0
	valid_frames = 0
	timings["loop"] = time.time()
	timings["fr"] = None
	dark_running_total = 0

	while True:
		# Increment the frame count every loop
		frames += 1

		# Form a string to let the user know we're real busy
		ui_subtext = "Scanned " + str(valid_frames - dark_tries) + " frames"
		if (dark_tries > 1):
			ui_subtext += " (skipped " + str(dark_tries) + " dark frames)"
		# Show it in the ui as subtext
		send_to_ui("S", ui_subtext)

		# Stop if we've exceeded the time limit (recognition clock starts only
		# after the first non-black/non-dark frame so warm-up does not consume it)
		timeout_kind = _recognition_timeout_kind(
			time.time(),
			timings["loop"],
			timings["fr"],
			float(timeout),
			float(acquisition_timeout),
		)
		if timeout_kind is not None:
			# Create a timeout snapshot if enabled
			if save_failed:
				make_snapshot(_("FAILED"))

			if timeout_kind == "acquisition" or dark_tries == valid_frames:
				print(_("All frames were too dark, please check dark_threshold in config"))
				print(_("Average darkness: {avg}, Threshold: {threshold}").format(avg=str(dark_running_total / max(1, valid_frames)), threshold=str(dark_threshold)))
				_notify("too_dark", dark_running_total / max(1, valid_frames), dark_threshold, valid_frames)
				exit(13)
			else:
				if end_report and video_confirmations > 1:
					# Without this the report reads as a contradiction: a best
					# certainty below the threshold, yet no authentication.
					print("Frames agreeing with the model: %d (this level needs %d)"
					      % (confirmations_seen, video_confirmations))
				_notify(
					"timeout",
					lowest_certainty * 10 if lowest_certainty < 10 else None,
					video_certainty * 10,
					frames,
					time.time() - (timings["fr"] or timings["loop"]),
					timeout,
					dark_frames=dark_tries,
				)
				exit(11)

		# Grab a single frame of video
		try:
			frame, gsframe = video_capture.read_frame()
		except SystemExit as camera_exit:
			cleanup()
			telemetry.finish_auth(camera_exit.code, frames, dark_tries)
			raise
		gsframe = clahe.apply(gsframe)

		# If snapshots have been turned on
		if save_failed or save_successful:
			# Start capturing frames for the snapshot
			if len(snapframes) < 3:
				snapframes.append(frame)

		# Create a histogram of the image with 8 values
		hist = cv2.calcHist([gsframe], [0], None, [8], [0, 256])
		# All values combined for percentage calculation
		hist_total = np.sum(hist)

		# If the image is empty or fully black due to a bad camera read,
		# skip to the next frame (checked before dividing by hist_total)
		darkness = 100 if hist_total == 0 else (hist[0] / hist_total * 100)
		if darkness == 100:
			black_tries += 1
			continue

		dark_running_total += darkness
		valid_frames += 1

		# If the image exceeds darkness threshold due to subject distance,
		# skip to the next frame
		if (darkness > dark_threshold):
			dark_tries += 1
			continue

		# First usable frame: start the recognition timeout window
		if timings["fr"] is None:
			timings["fr"] = time.time()

		# If the height is too high
		if scaling_factor != 1:
			# Apply that factor to the frame
			frame = cv2.resize(frame, None, fx=scaling_factor, fy=scaling_factor, interpolation=cv2.INTER_AREA)
			gsframe = cv2.resize(gsframe, None, fx=scaling_factor, fy=scaling_factor, interpolation=cv2.INTER_AREA)

		# If camera is configured to rotate = 1, check portrait in addition to landscape
		if rotate == 1:
			if frames % 3 == 1:
				frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
				gsframe = cv2.rotate(gsframe, cv2.ROTATE_90_COUNTERCLOCKWISE)
			if frames % 3 == 2:
				frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
				gsframe = cv2.rotate(gsframe, cv2.ROTATE_90_CLOCKWISE)

		# If camera is configured to rotate = 2, check portrait orientation
		elif rotate == 2:
			if frames % 2 == 0:
				frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
				gsframe = cv2.rotate(gsframe, cv2.ROTATE_90_COUNTERCLOCKWISE)
			else:
				frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
				gsframe = cv2.rotate(gsframe, cv2.ROTATE_90_CLOCKWISE)

		# Get all faces from that frame as encodings
		# Upsamples 1 time
		face_locations = face_detector(gsframe, 1)
		# Loop through each face
		for fl in face_locations:
			if use_cnn:
				fl = fl.rect

			# Fetch the faces in the image
			face_landmark = pose_predictor(frame, fl)
			face_encoding = np.array(face_encoder.compute_face_descriptor(frame, face_landmark, 1))

			# Match this found face against a known face
			matches = np.linalg.norm(encodings - face_encoding, axis=1)

			# Get best match
			match_index = np.argmin(matches)
			match = matches[match_index]

			# Update certainty if we have a new low
			if lowest_certainty > match:
				lowest_certainty = match

			# Check if a match that's confident enough
			if 0 < match < video_certainty:
				confirmations_seen += 1
				if confirmations_seen < video_confirmations:
					# Keep scanning until enough separate frames agree. The break
					# leaves the per-face loop so one frame can only ever count
					# once, however many faces it happens to contain.
					break

				timings["tt"] = time.time() - timings["st"]
				timings["fl"] = time.time() - (timings["fr"] or timings["loop"])

				# If set to true in the config, print debug text
				if end_report:
					def print_timing(label, k):
						"""Helper function to print a timing from the list"""
						print("  %s: %dms" % (label, round(timings[k] * 1000)))

					# Print a nice timing report
					print(_("Time spent"))
					print_timing(_("Starting up"), "in")
					print(_("  Open cam + load libs: %dms") % (round(max(timings["ll"], timings["ic"]) * 1000, )))
					print_timing(_("  Opening the camera"), "ic")
					print_timing(_("  Importing recognition libs"), "ll")
					print_timing(_("Searching for known face"), "fl")
					print_timing(_("Total time"), "tt")

					print(_("\nResolution"))
					width = video_capture.fw or 1
					print(_("  Native: %dx%d") % (height, width))
					# Save the new size for diagnostics
					scale_height, scale_width = frame.shape[:2]
					print(_("  Used: %dx%d") % (scale_height, scale_width))

					# Show the total number of frames and calculate the FPS by dividing it by the total scan time
					print(_("\nFrames searched: %d (%.2f fps)") % (frames, frames / timings["fl"]))
					print(_("Black frames ignored: %d ") % (black_tries, ))
					print(_("Dark frames ignored: %d ") % (dark_tries, ))
					print(_("Certainty of winning frame: %.3f") % (match * 10, ))

					print(_("Winning model: %d (\"%s\")") % (model_owner[match_index], models[model_owner[match_index]]["label"]))

				def notify_success():
					_notify(
						"success",
						match * 10,
						video_certainty * 10,
						models[model_owner[match_index]]["label"],
						frames,
						timings["fl"],
						dark_frames=dark_tries,
					)

				# Make snapshot if enabled
				if save_successful:
					make_snapshot(_("SUCCESSFUL"))

				# Run rubberstamps if enabled
				if config.getboolean("rubberstamps", "enabled", fallback=False):
					import rubberstamps

					send_to_ui("S", "")

					if "gtk_proc" not in vars():
						gtk_proc = None

					# execute() ends the process itself: sys.exit(0) when every
					# stamp passed, sys.exit(15) when one rejected. The card
					# must reflect the *final* PAM outcome, so it is sent only
					# once liveness has decided.
					try:
						rubberstamps.execute(config, gtk_proc, {
							"video_capture": video_capture,
							"face_detector": face_detector,
							"pose_predictor": pose_predictor,
							"clahe": clahe
						}, notifier=notifier)
					except SystemExit as stamp_exit:
						cleanup()
						telemetry.finish_auth(stamp_exit.code or 0, frames, dark_tries)
						if stamp_exit.code in (0, None):
							notify_success()
						else:
							_notify("rejected")
						raise
					# Defensive: execute() should never return.
					notify_success()
					exit(0)

				# End peacefully
				notify_success()
				exit(0)

		if exposure != -1:
			# For a strange reason on some cameras (e.g. Lenoxo X1E) setting manual exposure works only after a couple frames
			# are captured and even after a delay it does not always work. Setting exposure at every frame is reliable though.
			video_capture.internal.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1.0)  # 1.0 selects manual exposure
			video_capture.internal.set(cv2.CAP_PROP_EXPOSURE, float(exposure))
