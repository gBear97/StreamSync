# Deploy the StreamSync landing page to an S3 static website.
# Prereq: run `aws configure` once with your AWS access key (2 minutes).
# Usage:  powershell -File deploy_aws.ps1            (random bucket name)
#         powershell -File deploy_aws.ps1 -Bucket my-name -Region us-east-1

param(
    [string]$Bucket = "streamsync-landing-$(Get-Random -Maximum 99999999)",
    [string]$Region = "us-east-1"
)

$ErrorActionPreference = "Stop"

function Invoke-Aws {
    & aws @args
    if ($LASTEXITCODE -ne 0) {
        throw "aws $($args[0..1] -join ' ') failed with exit code $LASTEXITCODE"
    }
}

$policyFile = Join-Path $env:TEMP "streamsync-bucket-policy-$PID.json"
$siteFile = Join-Path $env:TEMP "streamsync-website-$PID.json"

try {
    Write-Output "Creating bucket $Bucket in $Region..."
    if ($Region -eq "us-east-1") {
        Invoke-Aws s3api create-bucket --bucket $Bucket --region $Region | Out-Null
    } else {
        Invoke-Aws s3api create-bucket --bucket $Bucket --region $Region `
            --create-bucket-configuration "LocationConstraint=$Region" | Out-Null
    }

    Write-Output "Allowing public policy reads (this bucket only)..."
    Invoke-Aws s3api put-public-access-block --bucket $Bucket --public-access-block-configuration `
        'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=false,RestrictPublicBuckets=false'

    @"
{"Version":"2012-10-17","Statement":[{"Sid":"PublicRead","Effect":"Allow","Principal":"*","Action":"s3:GetObject","Resource":"arn:aws:s3:::$Bucket/*"}]}
"@ | Out-File -Encoding ascii $policyFile
    Invoke-Aws s3api put-bucket-policy --bucket $Bucket --policy "file://$policyFile"

    '{"IndexDocument":{"Suffix":"index.html"}}' | Out-File -Encoding ascii $siteFile
    Invoke-Aws s3api put-bucket-website --bucket $Bucket --website-configuration "file://$siteFile"

    Write-Output "Uploading index.html..."
    Invoke-Aws s3 cp "$PSScriptRoot\index.html" "s3://$Bucket/index.html" `
        --content-type "text/html; charset=utf-8" --cache-control "max-age=300"
} finally {
    Remove-Item $policyFile, $siteFile -Force -ErrorAction SilentlyContinue
}

$dashRegions = @(
    'us-east-1', 'us-west-1', 'us-west-2', 'eu-west-1',
    'ap-southeast-1', 'ap-southeast-2', 'ap-northeast-1',
    'sa-east-1', 'us-gov-west-1'
)
$sep = if ($dashRegions -contains $Region) { '-' } else { '.' }

Write-Output ""
Write-Output "LIVE:  http://$Bucket.s3-website$sep$Region.amazonaws.com"
Write-Output "(HTTP only - add CloudFront in front of it for HTTPS and a custom domain.)"
