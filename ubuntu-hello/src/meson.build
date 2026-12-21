if meson.is_subproject()
  project(
    'ubuntu-hello',
    'cpp',
    license: 'MIT',
    version: run_command('python3', join_paths(meson.current_source_dir(), '..', '..', 'scripts', 'read-version.py'), check: true).stdout().strip(),
    meson_version: '>= 0.61.0',
  )
endif


datadir = get_option('prefix') / get_option('datadir') / 'ubuntu-hello'
py_conf = configuration_data(paths_dict)
py_conf.set('data_dir', datadir)
py_conf.set('localedir', get_option('prefix') / get_option('localedir'))
py_conf.set('gettext_package', 'ubuntu-hello')

py = import('python').find_installation(paths_dict.get('python_path'))
py.dependency()

py_paths = configure_file(
    input: 'paths.py.in',
    output: 'paths.py',
    configuration: py_conf,
)

py_i18n = configure_file(
    input: 'i18n.py.in',
    output: 'i18n.py',
    configuration: py_conf,
)

py_sources = [
    'cli/__init__.py',
    'cli/add.py',
    'cli/clear.py',
    'cli/config.py',
    'cli/disable.py',
    'cli/keyring.py',
    'cli/list.py',
    'cli/remove.py',
    'cli/set.py',
    'cli/snap.py',
    'cli/test.py',
    'cli.py',
    'compare.py',
    'enroll_capture.py',
    'frame_text.py',
    'config_edit.py',
    'config_ensure.py',
    'keyring_crypto.py',
    'keyring_restore.py',
    'notify.py',
    'telemetry.py',
    'telemetry_exporter.py',
    'paths_factory.py',
    'wallet_backend.py',
    'recorders/__init__.py',
    'recorders/ffmpeg_reader.py',
    'recorders/pyv4l2_reader.py',
    'recorders/v4l2.py',
    'recorders/video_capture.py',
    'rubberstamps/__init__.py',
    'rubberstamps/hotkey.py',
    'rubberstamps/nod.py',
    'snapshot.py',
]

# Include PAM module
if get_option('install_in_site_packages')
    pysourcesinstalldir = join_paths(py.get_install_dir(), 'ubuntu-hello')
else  
    pysourcesinstalldir = get_option('py_sources_dir') != '' ? get_option('py_sources_dir') / 'ubuntu-hello' : join_paths(get_option('prefix'), get_option('libdir'), 'ubuntu-hello')
endif

pam_module_conf_data = configuration_data(paths_dict)
pam_module_conf_data.set('compare_script_path', join_paths(pysourcesinstalldir, 'compare.py'))
pam_module_conf_data.set('config_file_path', config_path)
pam_module_conf_data.set('cli_script_path', join_paths(pysourcesinstalldir, 'cli.py'))
subdir('pam')
if get_option('install_pam_config')
    # pamdir is inherited from the pam subproject
    pam_config = configure_file(
        input: 'pam-config/ubuntu-hello.in',
        output: 'pam-config',
        configuration: {'pamdir': pamdir}
    )
    install_data(
        pam_config,
        install_dir: get_option('prefix') / get_option('datadir') / 'pam-configs',
        install_mode: 'rwxr-xr-x',
        install_tag: 'pam',
        rename: 'ubuntu-hello',
    )
    install_data(
        'pam-config/ubuntu-hello-verify',
        install_dir: get_option('sysconfdir') / 'pam.d',
        install_mode: 'rw-r--r--',
        install_tag: 'pam',
        rename: 'ubuntu-hello-verify',
    )
endif

# One call per file keeps cli/, recorders/, rubberstamps/ subdirectories:
# install_data(preserve_path:) needs meson 0.64, Ubuntu 22.04 ships 0.61.
# fs.parent() only for the source paths: on a configure_file() output it names
# the build directory (paths.py / i18n.py landed under ubuntu-hello/src/).
fs = import('fs')
py_install = []
foreach py_source : py_sources
    py_install += [[py_source, fs.parent(py_source)]]
endforeach

# Default-on exporter; setup preserves explicit configuration and service masks.
telemetry_service = configure_file(
    input: 'ubuntu-hello-telemetry.service.in',
    output: 'ubuntu-hello-telemetry.service',
    configuration: {'python_path': py.full_path(), 'exporter_path': pysourcesinstalldir / 'telemetry_exporter.py'},
)
install_data(telemetry_service, 'telemetry.ini.example', install_dir: datadir, install_tag: 'meta')
py_install += [[py_i18n, '.'], [py_paths, '.']]
foreach py_entry : py_install
    py_source = py_entry[0]
    py_source_dir = py_entry[1]
    if get_option('install_in_site_packages')
        py.install_sources(
            py_source,
            subdir: py_source_dir == '.' ? 'ubuntu-hello' : 'ubuntu-hello' / py_source_dir,
            install_tag: 'py_sources',
        )
    else
        install_data(
            py_source,
            install_dir: py_source_dir == '.' ? pysourcesinstalldir : pysourcesinstalldir / py_source_dir,
            install_mode: 'r--r--r--',
            install_tag: 'py_sources',
        )
    endif
endforeach

install_data('logo.png', install_tag: 'meta')
# /run/ubuntu-hello (face-skip markers, notification ids) exists from boot.
install_data(
    '../tmpfiles.d/ubuntu-hello.conf',
    install_dir: get_option('prefix') / 'lib' / 'tmpfiles.d',
    install_mode: 'rw-r--r--',
    install_tag: 'meta',
)
# Immutable default used by postinst / CLI when dpkg skips a deleted conffile.
install_data(
    'config.ini',
    install_dir: datadir,
    install_mode: 'rw-r--r--',
    install_tag: 'meta',
)
package_scripts = [
    '../../scripts/telemetry-service.sh',
    '../../scripts/package-configure.sh',
    '../../scripts/package-gtk-onboard.sh',
    '../../scripts/package-prerm.sh',
    '../../packaging/flatpak/install-host.sh',
]
install_data(
    package_scripts,
    install_dir: datadir,
    install_mode: 'rwxr-xr-x',
    install_tag: 'meta',
)
install_data(
    '../../packaging/file-lists/ubuntu-hello.install',
    '../../packaging/file-lists/ubuntu-hello-gtk.install',
    '../../packaging/flatpak/data/com.github.ventura8.UbuntuHello.host.policy',
    install_dir: datadir,
    install_mode: 'r--r--r--',
    install_tag: 'meta',
)
autocomplete = configure_file(
    input: 'autocomplete/ubuntu-hello.in',
    output: 'autocomplete',
    configuration: configuration_data({ 'config_path': config_path })
)
install_data(
    autocomplete,
    install_dir: join_paths(get_option('prefix'), get_option('datadir'), 'bash-completion', 'completions'),
    install_mode: 'rwxr--r--',
    install_tag: 'bash_completion',
    rename: 'ubuntu-hello',
)

meson.add_install_script('install_config.py', meson.current_source_dir() / 'config.ini', confdir)
meson.add_install_script('bash', meson.current_source_dir() / '../../scripts/telemetry-service.sh', 'configure', datadir)

install_data('dlib-data/install.sh', 'dlib-data/Readme.md', install_dir: dlibdatadir, install_mode: 'rwxr--r--')

install_man('../ubuntu-hello.1')

# if get_option('fetch_dlib_data')
#     downloader = find_program('wget')
#     bunzip2 = find_program('bunzip2')

#     links = [ 
#         'https://github.com/davisking/dlib-models/raw/master/dlib_face_recognition_resnet_model_v1.dat.bz2',
#         'https://github.com/davisking/dlib-models/raw/master/mmod_human_face_detector.dat.bz2',
#         'https://github.com/davisking/dlib-models/raw/master/shape_predictor_5_face_landmarks.dat.bz2'
#     ]

#     archived_model_files = [
#         'dlib_face_recognition_resnet_model_v1.dat.bz2',
#         'shape_predictor_5_face_landmarks.dat.bz2',
#         'mmod_human_face_detector.dat.bz2'
#     ]

#     download = run_command(
#         'download',
#         links,
#         output: archived_model_files,
#         command: [downloader, '-O', '@OUTPUT@', '@INPUT@']
#     )

#     model_files = [
#         'dlib_face_recognition_resnet_model_v1.dat',
#         'shape_predictor_5_face_landmarks.dat',
#         'mmod_human_face_detector.dat'
#     ]

#     models = custom_target(
#         'models',
#         input: archived_model_files,
#         output: model_files,
#         command: [bunzip2, '-k', '@INPUT@'],
#     )

#     install_data(
#         model_files,
#         install_dir: join_paths(get_option('prefix'), get_option('libdir'), 'dlib_models'),
#     )

# endif

cli_path = join_paths(pysourcesinstalldir, 'cli.py')
conf_data = configuration_data({ 'script_path': cli_path, 'python_path': py.full_path() })

bin_name = 'ubuntu-hello'
bin = configure_file(
    input: 'bin/ubuntu-hello.in',
    output: bin_name,
    configuration: conf_data
)
install_data(
  bin,
  install_mode: 'rwxr-xr-x',
  install_dir: get_option('bindir'),
  install_tag: 'bin',
)
if get_option('fetch_dlib_data')
    meson.add_install_script('download_models.py', dlibdatadir)
endif
