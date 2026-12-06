"""All exceptions for Simple Salesforce"""
from typing import Any, Optional, Union


class SalesforceError(Exception):
    """Base Salesforce API exception"""

    message: str = \
        'Unknown error occurred for {url}. Response content: {content}'

    def __init__(
            self,
            url: str,
            status: int,
            resource_name: str,
            content: bytes):
        """Initialize the SalesforceError exception

        SalesforceError is the base class of exceptions in simple-salesforce

        Args:
            url: Salesforce URL that was called
            status: Status code of the error response
            resource_name: Name of the Salesforce resource being queried
            content: content of the response
        """
        super().__init__(self.message)
        self.url = url
        self.status = status
        self.resource_name = resource_name
        self.content = content

    def __str__(self) -> str:
        return self.message.format(url=self.url, content=self.content)

    def __unicode__(self) -> str:
        return self.__str__()


class SalesforceMoreThanOneRecord(SalesforceError):
    """
    Error Code: 300
    The value returned when an external ID exists in more than one record. The
    response body contains the list of matching records.
    """

    message = 'More than one record for {url}. Response content: {content}'


class SalesforceMalformedRequest(SalesforceError):
    """
    Error Code: 400
    The request couldn't be understood, usually because the JSON or XML body
    contains an error.
    """

    message = 'Malformed request {url}. Response content: {content}'


class SalesforceExpiredSession(SalesforceError):
    """
    Error Code: 401
    The session ID or OAuth token used has expired or is invalid. The response
    body contains the message and errorCode.
    """

    message = 'Expired session for {url}. Response content: {content}'


class SalesforceRefusedRequest(SalesforceError):
    """
    Error Code: 403
    The request has been refused. Verify that the logged-in user has
    appropriate permissions.
    """

    message = 'Request refused for {url}. Response content: {content}'


class SalesforceResourceNotFound(SalesforceError):
    """
    Error Code: 404
    The requested resource couldn't be found. Check the URI for errors, and
    verify that there are no sharing issues.
    """

    message = 'Resource {name} Not Found. Response content: {content}'

    def __str__(self) -> str:
        return self.message.format(name=self.resource_name,
                                   content=self.content)


class SalesforceAuthenticationFailed(SalesforceError):
    """
    Thrown to indicate that authentication with Salesforce failed.

    This exception is raised when authentication with Salesforce fails,
    typically during login or token validation. It maintains compatibility
    with the SalesforceError base class while providing a simplified
    constructor for authentication-specific error reporting.

    Args:
        code: Error code from Salesforce authentication response
        message: Descriptive error message from authentication failure
    """

    message = 'Authentication failed. Response content: {content}'

    def __init__(self, code: Union[str, int, None],
                 auth_message: Optional[str]) -> None:
        """Initialize SalesforceAuthenticationFailed exception.

        Args:
            code: Error code from Salesforce (can be string, int, or None)
            auth_message: Authentication failure message. Salesforce error
                responses may omit ``error_description``, so a non-string
                (e.g. None) is coerced rather than rejected — raising
                TypeError here would mask the authentication failure.
        """
        if not isinstance(auth_message, str):
            auth_message = '' if auth_message is None else str(auth_message)

        # Provide minimal context expected by SalesforceError.__init__
        url = 'authentication_endpoint'
        status = 401
        resource_name = 'Authentication'
        content = auth_message.encode('utf-8')

        super().__init__(url, status, resource_name, content)
        self.code = code
        self.auth_message = auth_message

    def __str__(self) -> str:
        """Return string representation of the authentication error."""
        if self.code is not None:
            return f'Authentication failed (code: {self.code}): {self.auth_message}'
        return f'Authentication failed: {self.auth_message}'


class SalesforceGeneralError(SalesforceError):
    """
    A non-specific Salesforce error.
    """

    message = 'Error Code {status}. Response content: {content}'

    def __str__(self) -> str:
        return self.message.format(status=self.status, content=self.content)


class SalesforceOperationError(Exception):
    """Base error for Bulk API 2.0 operations"""


class SalesforceBulkV2LoadError(SalesforceOperationError):
    """
    Error occurred during bulk 2.0 load
    """


class SalesforceBulkV2ExtractError(SalesforceOperationError):
    """
    Error occurred during bulk 2.0 extract
    """


class SalesforceBulk2PageValidationError(SalesforceBulkV2ExtractError):
    """A downloaded Bulk 2.0 result page failed acceptance validation.

    The raw bytes of the page are preserved next to the download state so
    that the failure can be inspected; no partial page is ever handed to
    callers as an accepted page.
    """


class SalesforceBulk2RecordCountMismatch(SalesforceBulk2PageValidationError):
    """The number of logical CSV data rows differs from the service count."""

    def __init__(
            self,
            job_id: str,
            locator: str,
            service_count: int,
            actual_count: int,
            raw_file: Optional[str] = None,
            ) -> None:
        self.job_id = job_id
        self.locator = locator
        self.service_count = service_count
        self.actual_count = actual_count
        self.raw_file = raw_file
        super().__init__(
            f"Bulk 2.0 page validation failed for job {job_id!r} "
            f"locator {locator!r}: service reported {service_count} "
            f"records but the complete CSV contains {actual_count} data "
            f"rows"
            + (f" (raw page: {raw_file})" if raw_file else "")
            )


class SalesforceBulk2UnterminatedQuote(SalesforceBulk2PageValidationError):
    """A complete page ends while a quoted CSV field is still open."""

    def __init__(
            self,
            job_id: str,
            locator: str,
            offset: int,
            raw_file: Optional[str] = None,
            ) -> None:
        self.job_id = job_id
        self.locator = locator
        self.offset = offset
        self.raw_file = raw_file
        super().__init__(
            f"Bulk 2.0 page validation failed for job {job_id!r} "
            f"locator {locator!r}: unterminated quoted CSV field starting "
            f"at byte offset {offset}"
            + (f" (raw page: {raw_file})" if raw_file else "")
            )


class SalesforceBulk2PagePrefixDivergence(
        SalesforceBulkV2ExtractError
        ):
    """A re-fetched page prefix no longer matches the locally held bytes.

    Raised while comparing a versioned re-fetch against the raw prefix
    received from an earlier truncated attempt.  ``offset`` is the absolute
    byte offset of the first differing byte; the stale prefix and its
    continuation eligibility must be discarded and the locator re-fetched.
    """

    def __init__(
            self,
            job_id: str,
            locator: str,
            reason: str,
            offset: int = 0,
            expected: Optional[Union[bytes, str]] = None,
            actual: Optional[Union[bytes, str]] = None,
            prefix_length: Optional[int] = None,
            ) -> None:
        self.job_id = job_id
        self.locator = locator
        self.reason = reason
        self.offset = offset
        self.expected = expected
        self.actual = actual
        self.prefix_length = prefix_length
        #: Parsed response headers of the divergent attempt, when available.
        self.headers: Any = None
        if reason == "version":
            message = (
                f"Bulk 2.0 page version changed for job {job_id!r} "
                f"locator {locator!r}: stored credential {expected!r} "
                f"vs returned credential {actual!r}; the received prefix "
                f"and its resume eligibility are invalidated"
                )
        else:
            message = (
                f"Bulk 2.0 page prefix divergence for job {job_id!r} "
                f"locator {locator!r} at byte offset {offset}: local prefix "
                f"has {expected!r} but the re-fetched page has {actual!r}; "
                f"the prefix and its resume eligibility are invalidated"
                )
        super().__init__(message)


class SalesforceBulk2DownloadStateError(SalesforceBulkV2ExtractError):
    """Persistent resumable download state is missing or inconsistent."""
