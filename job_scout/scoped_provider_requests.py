"""Exact employer GET targets shared by production fences and disposable proof checks."""
from urllib.parse import quote


def scoped_job_get_urls(provider, coordinates, expected):
    """Return only the established provider posting/detail/form endpoints."""
    if provider == "ashby":
        board, post = coordinates
        allowed_urls = (
            f"https://api.ashbyhq.com/posting-api/job-board/{quote(board, safe='')}?includeCompensation=false",
            f"https://jobs.ashbyhq.com/{board}/{post}/application",
        )
    elif provider == "gem":
        board, post = coordinates
        allowed_urls = (f"https://api.gem.com/job_board/v0/{board}/job_posts/{post}", expected)
    elif provider == "recruitee":
        allowed_urls = (expected, expected + "/c/new")
    elif provider == "breezy":
        allowed_urls = (expected, expected+"/apply")
    elif provider == "personio":
        board, post = coordinates
        allowed_urls = (expected, f"https://{board}/job/{post}/apply?language=en", f"https://{board}/job/{post}/apply?language=de")
    elif provider == "workable":
        board,post=coordinates
        canonical=f"https://apply.workable.com/{board}/j/{post}"
        allowed_urls=(f"https://apply.workable.com/api/v1/widget/accounts/{board}",
                      f"https://apply.workable.com/api/v2/accounts/{board}/jobs/{post}",canonical,canonical+"/apply",canonical+"/apply/")
    elif provider in {"pinpoint", "teamtailor"}:
        allowed_urls = (expected, expected + "/applications/new")
    else:
        raise ValueError("provider lacks an exact request contract")
    return allowed_urls
