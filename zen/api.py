import functools
import hashlib
import io
import json
import logging
import requests
import os

logger = logging.getLogger("zen.api")

DEV = 'dev'
PROD = 'prod'
PREFIX = dict(
    dev="10.5072",
    prod="10.5281")
HOSTS = dict(
    dev='https://sandbox.zenodo.org',
    prod='https://zenodo.org')
TOKENS = dict(
    prod=os.environ.get("ZENODO_TOKEN_PROD"),
    dev=os.environ.get("ZENODO_TOKEN_DEV"))

HEADERS = {"Content-Type": "application/json"}
UPLOAD_TYPES = ['publication', 'poster', 'presentation', 'dataset',
                'image', 'video/audio', 'software', 'lesson']


__ALL__ = ['create_id', 'upload_file', 'update_metadata',
           'publish', 'list_items', 'ZenodoApiError']


def _is_online():
    online = True
    try:
        requests.get('http://google.com')
    except requests.ConnectionError:
        online = False
    finally:
        return online


class ZenodoApiError(BaseException):
    pass


# archives.ismir.net (Mod_Security) answers 406 to the default
# python-requests User-Agent, and the error page used to be uploaded as the PDF.
DOWNLOAD_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ISMIR-conference-archive)"}


def _load_sha256sums():
    '''Optional checksum list (`shasum -a 256` format) from $ISMIR_SHA256SUMS,
    keyed by file basename.'''
    path = os.environ.get("ISMIR_SHA256SUMS")
    if not path:
        return None
    sums = {}
    with open(path) as fh:
        for line in fh:
            if line.strip():
                digest, name = line.split(None, 1)
                sums[os.path.basename(name.strip().lstrip('*'))] = digest.lower()
    return sums


def download_verified_pdf(url):
    '''Download a PDF and refuse anything that is not the expected file.

    Raises ZenodoApiError if the HTTP status is not 200, the body is not a PDF,
    or (when $ISMIR_SHA256SUMS is set) the SHA-256 is missing or differs.
    '''
    res = requests.get(url, headers=DOWNLOAD_HEADERS, timeout=300)
    if res.status_code != 200:
        raise ZenodoApiError(f"Download failed ({res.status_code}): {url}")
    content = res.content
    if not content.startswith(b'%PDF'):
        raise ZenodoApiError(f"Not a PDF ({len(content)} bytes): {url}")
    sums = _load_sha256sums()
    if sums is not None:
        basename = os.path.basename(url)
        digest = hashlib.sha256(content).hexdigest()
        if basename not in sums:
            raise ZenodoApiError(f"No checksum listed for {basename}")
        if digest != sums[basename]:
            raise ZenodoApiError(f"Checksum mismatch for {basename}: {digest}")
    return content


def verify_token(func):
    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        stage = kwargs.get('stage', None)
        if stage is None:
            raise ValueError('zen.api requires the keyword `stage=...` '
                             'is provided for all calls.')
        if TOKENS[stage] is None:
            raise EnvironmentError("Access token for '{}' is unset.".format(stage))

        if not _is_online():
            raise ZenodoApiError('not connected to the internet!')

        return func(*args, **kwargs)
    return wrapped


@verify_token
def create_id(stage=DEV):
    """Create a new Zenodo ID.

    Parameters
    ----------
    stage : str
        One of [dev, prod]; defines the deployment area to use.

    Returns
    -------
    zid : str or None
        Returns a string ID on success, or None.

    Raises
    ------
    ZenodoApiError on failure
    """
    resp = requests.post(
        '{host}/api/deposit/depositions?access_token={token}'
        .format(host=HOSTS[stage], token=TOKENS[stage]),
        data="{}", headers=HEADERS)

    if resp.status_code >= 300:
        raise ZenodoApiError(resp.json())

    return resp.json().get('id')


@verify_token
def upload_file(zid, filepath, fp=None, stage=DEV):
    '''Upload a filepath (local or URL) to zenodo, given an id.

    Parameters
    ----------
    zid : int
        Zenodo identifier

    filepath : str
        Path to a local file or a URL.

    fp : bytestring or file iterator, or None
        Optionally, the file pointer for uploading.

    Returns
    -------
    response : dict
        Response object from Zenodo.
    '''
    basename = os.path.basename(filepath)
    fext = os.path.splitext(filepath)[-1].strip('.')
    if filepath.startswith('http') and fp is None:
        fp = io.BytesIO(download_verified_pdf(filepath))

    files = {'file': (basename, fp or open(filepath, 'rb'),
                      'application/{}'.format(fext))}
    resp = requests.post(
        "{host}/api/deposit/depositions/{zid}/"
        "files?access_token={token}".format(zid=zid, token=TOKENS[stage],
                                            host=HOSTS[stage]),
        files=files)
    if resp.status_code >= 300:
        raise ZenodoApiError(resp.json())

    return resp.json()


@verify_token
def update_metadata(zid, metadata, stage=DEV):
    '''Update a record's metadata given a Zenodo ID.

    Parameters
    ----------
    zid : int
        Requested Zenodo ID.

    metadata : dict
        Zenodo metadata object; see ... for more info.

    Returns
    -------
    response : dict
        Zenodo repsonse object.
        See ... for more details.
    '''
    data = {"metadata": metadata}
    resp = requests.put(
        "{host}/api/deposit/depositions/{zid}"
        "?access_token={token}".format(zid=zid, token=TOKENS[stage],
                                       host=HOSTS[stage]),
        data=json.dumps(data), headers=HEADERS)
    if resp.status_code >= 300:
        raise ZenodoApiError(resp.json())
    return resp.json()


@verify_token
def publish(zid, stage=DEV):
    '''Publish a staged deposition for a given Zenodo ID.

    Parameters
    ----------
    zid : int
        Requested Zenodo ID.

    Returns
    -------
    response : dict
        Zenodo repsonse object.
        See ... for more details.
    '''
    resp = requests.post(
        "{host}/api/deposit/depositions/{zid}/"
        "actions/publish?access_token={token}".format(zid=zid,
                                                      token=TOKENS[stage],
                                                      host=HOSTS[stage]))
    if resp.status_code >= 300:
        raise ZenodoApiError(resp.json())
    return resp.json()


@verify_token
def get(zid, stage=DEV):
    '''Get the resource for a given Zenodo ID.

    Parameters
    ----------
    zid : int
        Requested Zenodo ID.

    Returns
    -------
    response : dict
        Zenodo repsonse object.
        See ... for more details.
    '''
    resp = requests.get(
        "{host}/api/deposit/depositions/{zid}"
        "?access_token={token}".format(zid=zid,
                                       token=TOKENS[stage],
                                       host=HOSTS[stage]))
    if resp.status_code >= 300:
        raise ZenodoApiError(resp.json())
    return resp.json()


@verify_token
def delete_draft(zid, stage=DEV):
    '''Delete an unpublished deposition (draft). Zenodo refuses this for
    published records, so it can never remove a minted DOI.'''
    resp = requests.delete(
        "{host}/api/deposit/depositions/{zid}"
        "?access_token={token}".format(zid=zid,
                                       token=TOKENS[stage],
                                       host=HOSTS[stage]))
    if resp.status_code >= 300:
        raise ZenodoApiError(f"Could not delete draft {zid} ({resp.status_code})")
    return True


@verify_token
def list_items(stage=DEV):
    resp = requests.get(
        "{host}/api/deposit/depositions/?access_token={token}"
        .format(token=TOKENS[stage], host=HOSTS[stage]))

    if resp.status_code >= 300:
        raise ZenodoApiError(resp.json())
    return resp.json()
