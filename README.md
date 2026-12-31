# apt-transport-s3

Allow to have a privately hosted apt repository on S3. Access keys are read from
`/etc/apt/s3auth.conf`, the usual environment variables, AWS credential files,
or an IAM role if the machine has access to the AWS metadata server on
169.254.169.254.

[License and Copyright]: #license--copyright
[Requirements]: #requirements
[Configuration]: #configuration
[Usage]: #usage
[Contribution]: #contribution

## Table of Contents

1. [License & Copyright][License and Copyright]
2. [Requirements][Requirements]
3. [Configuration][Configuration]
4. [Usage][Usage]
5. [Contribution][Contribution]

## License & Copyright

```text
# Copyright (C) 2018- Mayara Cloud Ltd.
# Copyright (C) 2016-2018 Claranet Ltd.
# Copyright (C) 2014-2016 Bashton Ltd.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA 02110-1301, USA.
```

## Requirements

### Additional package dependencies (except installed by default in Debian)

1. python-configobj

## Configuration

To determine AWS credentials, apt-transport-s3 uses the following sources in
order:

1. `/etc/apt/s3auth.conf`
2. `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_SESSION_TOKEN`
3. `~/.aws/credentials`
4. [IAM role](http://docs.aws.amazon.com/AWSEC2/latest/UserGuide/iam-roles-for-amazon-ec2.html)

To determine the AWS region, it uses:

1. `/etc/apt/s3auth.conf`
2. `AWS_REGION`
3. `~/.aws/config`
4. EC2 instance metadata

`AWS_PROFILE` selects the profile and defaults to `default`. Named profiles use
`[profile name]` sections in the AWS config file and `[name]` sections in the
credentials file. `AWS_SHARED_CREDENTIALS_FILE` and `AWS_CONFIG_FILE` can
override the default file locations. Missing files and profiles fall through
to the next source; malformed files produce an error.

`Region` sets the default AWS region (falling back to `AWS_REGION`, the
selected AWS config profile, and then EC2 instance metadata). When using
Amazon S3 without a custom `Endpoint`, if a bucket is in a different region
the transport automatically follows S3 HTTP 301 redirects using the
`x-amz-bucket-region` header, re-signs the request, and caches the resolved
region per bucket for the session (supporting multiple buckets across regions).
Setting `Region` to match your bucket still avoids the initial 301 round-trip.

Setting `Endpoint` allows for using S3-compatible providers other than Amazon
AWS. When `Endpoint` is set, automatic 301 region redirection is disabled and
`Region` is used only for request signing.

Symlinks created through an [s3fs](https://github.com/s3fs-fuse/s3fs-fuse)
mount of the bucket (for example by aptly's `symlink` link method) are
followed within the bucket. For absolute targets,
set `SymlinkRoot` to the path the bucket was mounted at when the links were
created.

Example of s3auth.conf file:

```text
AccessKeyId     = myaccesskey
SecretAccessKey = mysecretaccesskey
Region          = 'us-east-1'
Endpoint        = 'nyc3.digitaloceanspaces.com'
PathStyle       = True
```

Example of `~/.aws/credentials` file (alternative to setting credentials in `s3auth.conf`):

```text
[default]
aws_access_key_id=myaccesskey
aws_secret_access_key=mysecretaccesskey
aws_session_token=mysessiontoken
```

Example of `~/.aws/config` file (alternative to setting region in `s3auth.conf`):

```text
[default]
region=us-east-1
```

### Minimal IAM policy for accessing repository

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "VisualEditor0",
            "Effect": "Allow",
            "Action": [
                "s3:GetObject",
                "s3:ListBucket"
            ],
            "Resource": [
                "arn:aws:s3:::[BUCKET_ID]/*",
                "arn:aws:s3:::[BUCKET_ID]"
            ]
        }
    ]
}
```

## Usage

Install the .deb package from the releases page.  The bucket repo should be
specified using an s3:// prefix, for example:

`deb s3://aptbucketname/repo/ trusty main contrib non-free`

if you need to use a proxy to connect to the internet you can specify this
as an APT configuration directive (for example in
/etc/apt/apt.conf.d/90apt-transport-s3)

`Acquire::http::Proxy "http://myproxy:3128/";`

Bucket name hosting repo can not contain dots in it's name as this (according
to
[AWS S3 naming convention](https://docs.aws.amazon.com/AmazonS3/latest/dev/BucketRestrictions.html))
will invalidate virtual host style paths TLS certificates.

## Testing

Run the unit test matrix with `make tests`. This requires
[uv](https://docs.astral.sh/uv/) to install the latest stable patch release of
CPython 3.9 through 3.14. Each version runs in an isolated environment under
`.venv/matrix`, with a minimum of 98% coverage. The resulting matrix is written
to `test-report.md`. Set `PYTHON_VERSIONS` to test a subset, for example
`make tests PYTHON_VERSIONS=3.9`.

The module will run in interactive mode.  It accepts on `stdin` and outputs on
`stdout`.  The messages it accepts on stdin
are in the following format and
[documented here](http://www.fifi.org/doc/libapt-pkg-doc/method.html/index.html#abstract).

```text
600 URI Acquire
URI:s3://my-s3-repository/project-a/dists/trusty/main/binary-amd64/Packages
Filename:Packages.downloaded
Fail-Ignore:true
Index-File:true

```

This message will trigger an s3 get from the above bucket and key and save it to
Filename.  It needs a blank line after the message to trigger the processing by
the s3 method.

## Contribution

If you want to contribute a patch via PR please create it against development
branch. Patches via email are welcome as well.
