import hashlib
import json
import os
import random
import re
import shutil
import tarfile
import time
import zipfile
from typing import Callable, Dict, List, Optional

import magic
import requests
import supervisely as sly
from supervisely.api.module_api import ApiField
from supervisely.io.fs import (
    archive_directory,
    dir_empty,
    file_exists,
    get_file_name,
    get_subdirs,
    list_dir_recursively,
    silent_remove,
)
from supervisely.io.json import load_json_file
from tqdm import tqdm

import globals as g


class NotEnoughDiskSpaceError(Exception):
    """
    Not enough disk space error
    """

    def __init__(self, message: str):
        super().__init__(message)


class ExpiredAccessError(Exception):
    """
    Error that indicates that access to backup has expired
    """

    def __init__(self, message: str):
        super().__init__(message)


class NoArchiveError(Exception):
    """
    Error that tells why the archive of the project cannot be downloaded
    """


class StorageUnreachableError(NoArchiveError):
    """
    The API cannot reach the storage of archives, or the API itself does not answer
    """


class StorageBusyError(Exception):
    """
    The storage has no free place for this download now

    :param retry_after: seconds the storage asks to wait
    """

    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__("The storage is busy")


def raise_exception_with_troubleshooting_link(error: Exception) -> None:
    """
    Raise exception with troubleshooting link

    :param error: exception
    """

    error.args = (
        f"Something went wrong, read the <a href={g.troubleshooting_link}>Troubleshooting Instructions</a>. If this does not help, please contact us.",
    )
    raise error


EXPIRED_ACCESS_TITLE = (
    # "Your project backup is still active, but the access has expired due to moving to long-term storage."
    f"The access to backup has expired. <a href={g.expired_access_link}>More Info</a>"
)
EXPIRED_ACCESS_DESCRIPTION = f"Please contact support to restore your data."

# 3 h 45 min of 4 hours
RENEW_AFTER_SHARE = 15 / 16
# a link can end during a long download
LINK_REFUSED_STATUSES = (401, 403, 404, 410)

# too many downloads at the moment
STORAGE_BUSY_STATUSES = (429, 503)
BUSY_MESSAGE = "The storage of archives is busy. The download starts or goes on by itself, waiting"
UNREACHABLE_MESSAGE = (
    "The storage of archives can't be reached. The download starts or goes on by itself, waiting"
)
FIRST_PAUSE_SEC = 5
MAX_PAUSE_SEC = 120
MAX_RETRY_AFTER_SEC = 600
# without a single new byte
MAX_WAIT_SEC = 6 * 60 * 60
# a large archive can take long for each percent
SHOW_PROGRESS_SEC = 60

NO_RIGHTS_MESSAGE = (
    "You don't have the rights to download this project. "
    "Please ask an admin or a developer of the team to restore or download it."
)
NO_ARCHIVE_MESSAGE = (
    "This project has no archive. "
    "Please check that the project is archived and isn't in the trash bin."
)
MISSING_ARCHIVE_MESSAGE = "The archive of this project is not available. Please contact support."
UNAVAILABLE_MESSAGE = "The archive can't be reached right now. Please try again later."
DAMAGED_MESSAGE = (
    "The archive was not downloaded correctly. "
    "Please try again and contact support if it happens again."
)


def set_output_expired_access(task_id: int) -> Dict:
    """
    Set task output for expired access error
    """

    output = {
        ApiField.GENERAL: {
            "icon": {
                "className": "zmdi zmdi-alert-triangle",
                "color": "#ff83a6",
                "backgroundColor": "#ffeae9",
                # "color": "#f5a040",
                # "backgroundColor": "#ffdeb9",
            },
            "title": EXPIRED_ACCESS_TITLE,
            "description": EXPIRED_ACCESS_DESCRIPTION,
            "showLogs": False,
            "isError": True,
        }
    }

    resp = g.api.post(
        "tasks.output.set",
        {ApiField.TASK_ID: task_id, ApiField.OUTPUT: output},
    )
    return resp.json()


def raise_exception_expired_access():
    """
    Log expired access warning and stop the app
    """
    sly.logger.warning("Downloading has failed: data access expired, please contact support.")
    set_output_expired_access(g.task_id)
    raise ExpiredAccessError(EXPIRED_ACCESS_TITLE)


def get_md5(link: str, response: requests.Response) -> Optional[str]:
    """
    Get MD5 of the whole file, if the storage tells it

    :param link: link to file
    :param response: response of the storage
    :return: MD5 or None
    """

    # S3 gives it as ETag, but not for a file that was uploaded in parts
    etag = response.headers.get("etag", "").strip('"')
    if is_s3_link(link) and re.fullmatch(r"[0-9a-f]{32}", etag):
        return etag
    return None


class ArchiveLink:
    """
    Link to a file of the archive. It must be made as soon as the link is received:
    the time is counted from then, as the clock of this computer may be wrong

    :param url: address of the file
    """

    def __init__(self, url: str):
        self.url = url
        lifetime = re.search(r"[?&]X-Amz-Expires=(\d+)", url)
        self._renew_time = (
            time.monotonic() + int(lifetime[1]) * RENEW_AFTER_SHARE if lifetime else None
        )

    def is_ending(self) -> bool:
        """
        Check if it is time to get another link

        :return: True if it is, False if not or if the end of the link is not known
        """

        return self._renew_time is not None and time.monotonic() > self._renew_time


def is_s3_link(link: str) -> bool:
    """
    Check if the link leads to an S3 storage

    :param link: link to file
    :return: True if it is
    """

    return "X-Amz-Signature=" in link


def get_retry_after(response: requests.Response) -> int:
    """
    Get seconds the storage asks to wait

    :param response: response of the storage
    :return: seconds, 0 if it does not ask
    """

    value = response.headers.get("retry-after", "")
    return min(int(value), MAX_RETRY_AFTER_SEC) if value.isdecimal() else 0


def wait_for_storage(message: str, pause_idx: int, retry_after: int = 0) -> None:
    """
    Pause a download and show it to the user. Pauses grow, and a part of them is random,
    so that downloads that were refused together do not come back together.

    :param message: message for the user
    :param pause_idx: number of pauses made in a row
    :param retry_after: seconds the storage asks to wait
    """

    pause = min(FIRST_PAUSE_SEC * 2 ** min(pause_idx, 10), MAX_PAUSE_SEC)
    pause = retry_after + pause * random.uniform(0.5, 1)
    message = f"{message} {round(pause)} s"
    sly.logger.info(message)
    sly.Progress(message, 1)  # it is shown in the list of tasks
    time.sleep(pause)


def download_file_from_storage(
    link: ArchiveLink,
    get_new_link: Callable[[], ArchiveLink],
    destination_path: str,
    ent_type: str,
) -> None:
    """
    Download file from storage with progress bar

    :param link: link to file
    :param get_new_link: returns another link to the file, for when the first ends or is refused
    :param destination_path: path to save file
    :param ent_type: type of archive
    """

    is_link_refused = False
    was_renewed_after_error = False
    sly.logger.info(f"Started downloading backup {ent_type}")

    retry_attemp = 0
    # many downloads share the storage, so the next bytes can take a while
    timeout = 60
    pause_idx = 0
    last_byte_time = time.monotonic()
    shown_time = last_byte_time

    total_size = None
    md5 = None
    file_hash = hashlib.md5()

    # nothing is known about a file left by an earlier run
    silent_remove(destination_path)

    while True:
        try:
            if is_link_refused or link.is_ending():
                new_link = get_new_link()
                if is_link_refused and new_link.url == link.url:
                    raise_exception_expired_access()
                link = new_link
                is_link_refused = False
            # closed before any pause: an open response keeps its place in the storage
            with open(destination_path, "ab") as file, requests.get(
                link.url.replace("dl=0", "dl=1"),
                stream=True,
                headers={"Range": f"bytes={file.tell()}-"},
                timeout=timeout,
            ) as response:
                if response.status_code in STORAGE_BUSY_STATUSES and is_s3_link(link.url):
                    raise StorageBusyError(get_retry_after(response))
                content_type = response.headers.get("content-type")
                available_content_types = [
                    "application/binary",
                    "application/zip",
                    "application/x-tar",
                ]
                if response.status_code != 206 and content_type not in available_content_types:
                    msg = f"Status code: {response.status_code}, content type: {content_type}."
                    sly.logger.warning(msg)
                    is_link_refused = response.status_code in LINK_REFUSED_STATUSES
                    # some storages answer an ended link with an error of another kind
                    if not is_link_refused and is_s3_link(link.url) and not was_renewed_after_error:
                        is_link_refused = was_renewed_after_error = True
                    raise requests.exceptions.RequestException(msg)
                if total_size is None:
                    total_size = int(response.headers.get("content-length", 0))
                    progress = sly.Progress(
                        f"Downloading backup {ent_type}...",
                        total_size,
                        is_size=True,
                        need_info_log=True,
                    )
                    md5 = get_md5(link.url, response)
                sly.logger.debug("Connection established")
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        retry_attemp = 0
                        pause_idx = 0
                        was_renewed_after_error = False
                        last_byte_time = time.monotonic()
                        file.write(chunk)
                        if md5:
                            file_hash.update(chunk)
                        progress.iters_done_report(len(chunk))
                        if shown_time is None or last_byte_time - shown_time > SHOW_PROGRESS_SEC:
                            progress.report_progress()
                            shown_time = last_byte_time
                size = file.tell()
            # a cut connection can look like the end of the file
            if size < total_size:
                raise requests.exceptions.RequestException(f"{size} of {total_size} bytes")
            if (total_size and size > total_size) or (md5 and file_hash.hexdigest() != md5):
                raise NoArchiveError(DAMAGED_MESSAGE)
        except (StorageBusyError, StorageUnreachableError) as e:
            if time.monotonic() - last_byte_time > MAX_WAIT_SEC:
                raise NoArchiveError(UNAVAILABLE_MESSAGE) from None
            if isinstance(e, StorageBusyError):
                wait_for_storage(BUSY_MESSAGE, pause_idx, e.retry_after)
            else:
                # there was a link before, so hours of downloading may be behind
                wait_for_storage(UNREACHABLE_MESSAGE, pause_idx)
            pause_idx += 1
            # the task shows the message about waiting until the progress is shown again
            shown_time = None
        except (NoArchiveError, ExpiredAccessError):
            raise
        except requests.exceptions.RequestException as e:
            retry_attemp += 1
            if timeout < 90:
                timeout += 10
            if retry_attemp == 9:
                if is_link_refused:
                    raise_exception_expired_access()
                raise NoArchiveError(UNAVAILABLE_MESSAGE) from None
            sly.logger.warning(
                f"The download was interrupted. It goes on by itself, try {retry_attemp} of 8"
            )
            if retry_attemp <= 4:
                time.sleep(5)
            elif 4 < retry_attemp < 9:
                # a download that has begun may have taken hours
                time.sleep(60 if total_size else 10)
        except Exception as e:
            retry_attemp += 1
            if retry_attemp == 3:
                raise_exception_with_troubleshooting_link(e)
            sly.logger.warning(f"Error: {str(e)}. Retrying ({retry_attemp}/2)")

        else:
            sly.logger.debug(f"{ent_type.capitalize()} downloaded successfully")
            break


def get_archive(project_info: sly.ProjectInfo, retries: Optional[int] = None) -> Dict:
    """
    Get addresses of the project archive

    :param project_info: sly.ProjectInfo
    :param retries: number of tries, the default of the SDK takes minutes
    :return: dict with addresses of files and annotations
    """

    try:
        archive = g.api.post(
            "projects.backup-archive.get", {ApiField.ID: project_info.id}, retries=retries
        ).json()
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 403:
            raise NoArchiveError(NO_RIGHTS_MESSAGE) from None
        if e.response.status_code == 410:
            raise NoArchiveError(MISSING_ARCHIVE_MESSAGE) from None
        if e.response.status_code != 404:
            raise
        # instances without this method give the addresses with the project
        archive = project_info.backup_archive
    except requests.exceptions.RetryError:
        raise StorageUnreachableError(UNAVAILABLE_MESSAGE) from None

    if not archive or not archive.get(ApiField.URL):
        raise NoArchiveError(NO_ARCHIVE_MESSAGE)
    return archive


def download_backup(project_info: sly.ProjectInfo):
    """
    Download backup from storage

    :param project_info: sly.ProjectInfo
    """

    start_time = time.monotonic()
    pause_idx = 0
    while True:
        try:
            # few tries, so that the user sees soon that the task waits
            archive = get_archive(project_info, retries=2)
            break
        except StorageUnreachableError:
            if time.monotonic() - start_time > MAX_WAIT_SEC:
                raise
            wait_for_storage(UNREACHABLE_MESSAGE, pause_idx)
            pause_idx += 1

    files_link = ArchiveLink(archive[ApiField.URL])
    annotations_url = archive.get(ApiField.ANN_URL)
    # its time runs while the files are downloaded
    annotations_link = ArchiveLink(annotations_url) if annotations_url else None

    download_file_from_storage(
        files_link,
        lambda: ArchiveLink(get_archive(project_info)[ApiField.URL]),
        g.archive_files_path,
        "files",
    )

    if annotations_link:
        download_file_from_storage(
            annotations_link,
            lambda: ArchiveLink(get_archive(project_info)[ApiField.ANN_URL]),
            g.archive_ann_path,
            "annotations",
        )


def is_tar_part(filename: str) -> bool:
    """
    Check if file is a part of tar archive

    :param filename: name of file
    :return: True if file is a part of tar archive, False otherwise
    """

    split_tar_pattern = r".+\.(tar\.\d{3})$"
    return bool(re.match(split_tar_pattern, filename))


def get_tar_parts(directory: str) -> List[str]:
    """
    Get list of tar parts in directory

    :param directory: path to directory
    :return: list of tar parts
    """

    tar_parts = []
    for filename in os.listdir(directory):
        full_path = os.path.join(directory, filename)
        if os.path.isfile(full_path) and is_tar_part(filename):
            tar_parts.append(full_path)
    return tar_parts


def combine_parts(parts_paths: str, output_path: str) -> str:
    """
    Combine parts of tar archive

    :param parts_paths: list of paths to parts
    :param output_path: path to save combined archive
    :return: path to combined archive
    """

    parts_paths = sorted(parts_paths)
    output_path = os.path.join(output_path, "combined_parts.tar")
    with open(output_path, "wb") as output_file:
        for part_path in parts_paths:
            with open(part_path, "rb") as part_file:
                data = part_file.read()
                output_file.write(data)
            os.remove(part_path)
    return output_path


def get_file_type(file_path: str) -> str:
    """
    Get file type by magic library

    :param file_path: path to file
    :return: file type
    """
    mime = magic.Magic()
    file_type = mime.from_file(file_path)
    if file_type.startswith("Zip archive"):
        file_type = "zip"
    elif file_type.startswith("POSIX tar archive"):
        file_type = "tar"
    else:
        raise ValueError(f"Unsupported file type: {file_type}")
    return file_type


def extract_tar_with_progress(archive_path: str, extract_dir: str, message: str) -> None:
    """
    Extract tar archive with progress bar

    :param archive_path: path to tar archive
    :param extract_dir: path to extract directory
    :param message: message for progress bar
    """

    with tarfile.open(archive_path, "r") as tar_ref:
        total_size = sum(file_info.size for file_info in tar_ref.getmembers())
        with tqdm(total=total_size, is_size=True, desc=message) as progress_bar:
            for file_info in tar_ref.getmembers():
                tar_ref.extract(file_info, path=extract_dir)
                progress_bar.update(file_info.size)


def extract_zip_with_progress(archive_path: str, extract_dir: str, message: str) -> None:
    """
    Extract zip archive with progress bar

    :param archive_path: path to zip archive
    :param extract_dir: path to extract directory
    :param message: message for progress bar
    """

    with zipfile.ZipFile(archive_path, "r") as zip_ref:
        total_size = sum(file_info.file_size for file_info in zip_ref.infolist())
        with tqdm(total=total_size, is_size=True, desc=message) as progress_bar:
            for file_info in zip_ref.infolist():
                zip_ref.extract(file_info, extract_dir)
                progress_bar.update(file_info.file_size)


def check_disk_space(source_path: str, dest_path: str) -> bool:
    """
    Check if there is enough disk space to process archive

    :param source_path: path to directory or file
    :param dest_path: path to directory
    :return: True if there is enough disk space, False otherwise
    """

    if os.path.isdir(os.path.abspath(source_path)):
        source_size = sum(os.path.getsize(f) for f in list_dir_recursively(source_path, True, True))
    else:
        source_size = os.path.getsize(os.path.abspath(source_path))
    dest_dir = os.path.dirname(os.path.abspath(dest_path))
    if dest_dir == "":
        dest_dir = "."
    free_space = shutil.disk_usage(dest_dir).free
    sly.logger.debug(f"Free space: {free_space}, required size: {source_size}")
    return free_space > source_size


def unzip_archive(archive_path: str, extract_path: str) -> None:
    """
    Unzip archive with progress bar

    :param archive_path: path to archive
    :param extract_path: path to extract directory
    """

    if not check_disk_space(archive_path, extract_path):
        raise_exception_with_troubleshooting_link(NotEnoughDiskSpaceError("Not enough disk space"))

    filename = get_file_name(archive_path)
    file_type = get_file_type(archive_path)
    if "annotations" in filename:
        message = "Extracting annotations"
    else:
        message = "Extracting files"
    sly.logger.info(f"{message}, please wait ...")
    try:
        if file_type == "tar":
            extract_tar_with_progress(archive_path, extract_path, message)
        elif file_type == "zip":
            extract_zip_with_progress(archive_path, extract_path, message)
    except Exception as e:
        raise_exception_with_troubleshooting_link(e)
    os.remove(archive_path)
    tar_parts = get_tar_parts(extract_path)
    if tar_parts:
        message = "Extracting combined parts"
        full_archive = combine_parts(tar_parts, extract_path)
        extract_tar_with_progress(full_archive, extract_path, message)
        os.remove(full_archive)


def get_file_list(temp_files_path: str) -> List[str]:
    """
    Get list of files in directory

    :param temp_files_path: path to directory
    :return: list of files
    """

    filenames = []
    for filename in os.listdir(temp_files_path):
        if os.path.isfile(os.path.join(temp_files_path, filename)):
            filenames.append(filename)
    return filenames


def create_reverse_mapping(filenames: str) -> dict:
    """
    Create reverse mapping for filenames

    :param filenames: list of filenames
    :return: reverse mapping
    """

    reverse_mapping = {}
    for filename in filenames:
        base_name, ext = os.path.splitext(filename)
        original_name = base_name.replace("-", "/") + ext
        reverse_mapping[original_name] = filename
    return reverse_mapping


def make_real_source_path(hash_value: str, temp_files_path: str, reverse_mapping: dict) -> str:
    """
    Make real source path for file

    :param hash_value: hash value
    :param temp_files_path: path to directory
    :param reverse_mapping: reverse mapping
    :return: real source path
    """

    if hash_value in reverse_mapping:
        new_name = reverse_mapping[hash_value]
        new_path = os.path.join(temp_files_path, new_name)
    else:
        return None
    return new_path


def copy_files_from_json_structure(
    json_data: dict, temp_files_path: str, reverse_mapping: dict, base_destination: str
) -> None:
    """
    Copy files from json structure to destination

    :param json_data: json data
    :param temp_files_path: path to directory
    :param reverse_mapping: reverse mapping
    :param base_destination: path to destination
    """

    datasets = json_data.get("datasets", [])

    for dataset in datasets:
        missed_hashes = []
        dataset_name = dataset.get("name")
        images = dataset.get("images", [])

        destination_folder = os.path.join(base_destination, dataset_name, "img")

        for image in images:
            hash_value = image.get("hash")
            name = image.get("name")
            real_source_path = make_real_source_path(hash_value, temp_files_path, reverse_mapping)
            if real_source_path is None:
                missed_hashes.append({"name": name, "hash": hash_value})
                continue
            destination_path = os.path.join(destination_folder, name)
            shutil.copy(real_source_path, destination_path)

        if len(missed_hashes) != 0:
            download_missed_hashes(missed_hashes, destination_folder, dataset_name)


def download_missed_hashes(missed_hashes: list, destination_folder: str, dataset_name: str) -> None:
    """
    Download missed hashes

    :param missed_hashes: list of missed hashes
    :param destination_folder: path to destination
    :param dataset_name: name of dataset
    """

    image_hashes = []
    image_destination_pathes = []
    errors = 0
    for m_hash in missed_hashes:
        name = m_hash["name"]
        image_destination_path = os.path.join(destination_folder, name)
        image_hash = m_hash["hash"]
        image_hashes.append(image_hash)
        image_destination_pathes.append(image_destination_path)
    while True:
        if errors > 4:
            sly.logger.warning(f"⚠️ Skipping retries for dataset '{dataset_name}'")
            break
        try:
            g.api.image.download_paths_by_hashes(image_hashes, image_destination_pathes)
            break
        except requests.HTTPError as e:
            errors += 1
            content_json = json.loads(e.response.content.decode("utf-8"))
            message = content_json.get("details", {}).get("message", [])
            if "Hashes not found" == message:
                try:
                    hashes = content_json.get("details", {}).get("hashes", [])
                except (json.JSONDecodeError, UnicodeDecodeError):
                    raise e
                sly.logger.warning(f"Skipping files with this hashes for dataset '{dataset_name}'")
                if len(hashes) != 0:
                    idxs_to_remove = [
                        index for index, d_hash in enumerate(image_hashes) if d_hash in hashes
                    ]
                    for index in sorted(idxs_to_remove, reverse=True):
                        image_hashes.pop(index)
                        image_destination_pathes.pop(index)


def move_files_to_project_dir(temp_files_path: str, proj_path: str) -> None:
    """
    Move files to project directory

    :param temp_files_path: path to directory
    :param proj_path: path to project directory
    """

    for item in os.listdir(temp_files_path):
        item_path = os.path.join(temp_files_path, item)
        destination_path = os.path.join(proj_path, item)

        if os.path.isdir(item_path):
            shutil.move(item_path, destination_path)
        else:
            shutil.move(item_path, proj_path)
    shutil.rmtree(temp_files_path)


def del_files(temp_files_path: str, hash_name_map_path: str) -> None:
    """
    Delete files

    :param temp_files_path: path to directory
    :param hash_name_map_path: path to file
    """

    shutil.rmtree(temp_files_path)
    os.remove(hash_name_map_path)


def import_project_by_type(api: sly.Api, proj_path: str) -> None:
    """
    Import project by type

    :param api: supervisely api
    :param proj_path: path to project
    """

    project_name = os.path.basename(os.path.normpath(proj_path))
    sly.logger.info(f"Uploading project with name [{project_name}] to instance")
    project_class: sly.Project = g.project_classes[g.project_type]
    if g.project_type == sly.ProjectType.IMAGES.value:
        check_shapes_in_images_project(proj_path)
    project_class.upload(proj_path, api, g.wspace_id, project_name, True)
    shutil.rmtree(proj_path)
    sly.logger.info("✅ Project successfully restored")


def handle_broken_ann(ann_path: str, meta: sly.ProjectMeta, keep_classes: list) -> sly.Annotation:
    """
    Handle broken annotation

    :param ann_path: path to annotation
    :param meta: project meta
    :param keep_classes: list of classes to keep
    :return: annotation
    """

    ann_name = os.path.basename(ann_path)
    ann_json = sly.json.load_json_file(ann_path)
    img_size = ann_json.get("size")  # {"height": 800, "width": 1067}
    if img_size is None:
        raise RuntimeError(f"Image size is not found in annotation: {ann_name}")
    img_size = img_size["height"], img_size["width"]
    description = ann_json.get("description", "")
    objects = ann_json.get("objects", [])
    tags = ann_json.get("tags", [])

    keep_labels = []
    for obj in objects:
        obj_class_name = obj.get("classTitle")
        if obj_class_name in keep_classes:
            try:
                label = sly.Label.from_json(obj, meta)
                keep_labels.append(label)
            except Exception as e:
                sly.logger.warning(
                    f"Skipping invalid object: {repr(e)}", extra={"ann_name": ann_name}
                )

    kepp_tags = []
    for tag in tags:
        try:
            tag = sly.Tag.from_json(tag, meta.tag_metas)
            kepp_tags.append(tag)
        except Exception as e:
            # * log error level to see what is wrong with annotation tags
            sly.logger.error(
                f"Skipping invalid tag: {repr(e)}", extra={"ann_name": ann_name}, exc_info=True
            )

    ann = sly.Annotation(
        img_size=img_size, labels=keep_labels, img_tags=kepp_tags, img_description=description
    )
    return ann


def create_empty_ann(item_path: str) -> sly.Annotation:
    """
    Create empty annotation

    :param item_path: path to item (image)
    :return: Annotation object
    """

    return sly.Annotation.from_img_path(item_path)


def check_shapes_in_images_project(project_dir: str) -> None:
    """
    Check shapes in images project

    :param project_dir: path to project
    """

    project_fs = sly.Project(project_dir, sly.OpenMode.READ)
    keep_classes = []  # will be used to filter annotations
    remove_classes = []  # will be used to remove classes from meta
    for obj_cls in project_fs.meta.obj_classes:
        if obj_cls.geometry_type != sly.Cuboid:
            keep_classes.append(obj_cls.name)
        else:
            sly.logger.warning(
                f"Class {obj_cls.name} has unsupported geometry type {obj_cls.geometry_type.name()}. "
                f"Class will be removed from meta and all annotations."
            )
            remove_classes.append(obj_cls.name)

    meta = project_fs.meta.delete_obj_classes(remove_classes)
    for dataset_fs in project_fs.datasets:
        dataset_fs: sly.Dataset
        for item_name in dataset_fs:
            ann_path = dataset_fs.get_ann_path(item_name)

            try:
                ann = sly.Annotation.load_json_file(ann_path, project_fs.meta)
                ann = ann.filter_labels_by_classes(keep_classes)
            except Exception as e:
                try:
                    ann = handle_broken_ann(ann_path, project_fs.meta, keep_classes)
                except Exception as e:
                    sly.logger.error(
                        f"Annotation file is broken. {repr(e)}. Skipping it.",
                        extra={"ann_path": ann_path},
                        exc_info=True,
                    )
                    item_path = dataset_fs.get_img_path(item_name)
                    ann = create_empty_ann(item_path)
            sly.json.dump_json_file(ann.to_json(), ann_path)
    project_fs.set_meta(meta)


def prepare_image_files():
    """
    Prepare image files
    """

    hash_name_map = load_json_file(g.hash_name_map_path)
    filenames = get_file_list(g.temp_files_path)
    reverse_map = create_reverse_mapping(filenames)
    copy_files_from_json_structure(hash_name_map, g.temp_files_path, reverse_map, g.proj_path)
    del_files(g.temp_files_path, g.hash_name_map_path)


def prepare_downloadable_archive():
    """
    Prepare archive with project in supervisely format and upload it to team files
    """

    tar_path = g.proj_path + ".tar"

    if not check_disk_space(g.proj_path, g.proj_path):
        raise_exception_with_troubleshooting_link(NotEnoughDiskSpaceError("Not enough disk space"))

    archive_directory(g.proj_path, tar_path)
    shutil.rmtree(g.proj_path)
    team_files_path = os.path.join(
        f"/tmp/supervisely/export/restore-archived-project/", str(g.task_id) + "_" + tar_path
    )
    upload_progress = []

    def _print_progress(monitor, upload_progress):
        if len(upload_progress) == 0:
            upload_progress.append(
                sly.Progress(
                    message=f"Uploading {tar_path}",
                    total_cnt=monitor.len,
                    ext_logger=sly.logger,
                    is_size=True,
                )
            )
        upload_progress[0].set_current_value(monitor.bytes_read)

    file_info = g.api.file.upload(
        g.team_id,
        tar_path,
        team_files_path,
        lambda m: _print_progress(m, upload_progress),
    )
    os.remove(tar_path)
    g.api.task.set_output_archive(g.task_id, file_info.id, tar_path)


@sly.handle_exceptions(has_ui=False)
def main():
    """
    Main function
    """
    try:
        download_backup(g.project_info)
    except ExpiredAccessError:
        return
    unzip_archive(g.archive_files_path, g.temp_files_path)
    if g.project_type == sly.ProjectType.IMAGES.value:
        if file_exists(g.archive_ann_path):
            unzip_archive(g.archive_ann_path, g.proj_path)
            prepare_image_files()
        else:
            sly.logger.debug("Attempting to restore images project with an old archive format")
            ds_dirs = get_subdirs(g.temp_files_path)
            for ds_dir in ds_dirs:
                if dir_empty(os.path.join(g.temp_files_path, ds_dir, "ann")):
                    raise FileNotFoundError(
                        f"No annotation files were found in dataset '{ds_dir}' when trying to restore images project with an old archive format"
                    )
            move_files_to_project_dir(g.temp_files_path, g.proj_path)
    else:
        move_files_to_project_dir(g.temp_files_path, g.proj_path)

    if g.download_mode:
        prepare_downloadable_archive()
    else:
        import_project_by_type(g.api, g.proj_path)


if __name__ == "__main__":
    sly.main_wrapper("main", main)
