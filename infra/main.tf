terraform {
  required_version = ">= 1.16"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
  # ponytail: local state, one laptop; S3 backend when a second machine or CI deploys
}

variable "profile" { default = "default" }
variable "region" { default = "eu-west-1" }
variable "app_token" { sensitive = true }          # any long random string; the UI prompts for it
variable "budget_email" { default = "" }           # empty disables the $10/month account-wide budget alarm
variable "instance_type" { default = "r8a.large" } # long jobs: fastest single thread per $; spot ~ $0.047/h in eu-west-1
variable "arch" { default = "x86_64" }             # measured 193 s vs 331 s on arm64 for the same clip; vidstab is single-threaded
variable "max_worker_instances" {
  type        = number
  default     = 3
  description = "Maximum number of concurrent EC2 spot worker instances for long jobs"
}
variable "github_repo" {
  type        = string
  default     = "fok666/derattler"
  description = "GitHub repository (owner/repo) authorized to assume the benchmark role via OIDC"
}
variable "create_github_oidc_provider" {
  type        = bool
  default     = false
  description = "Set to true if token.actions.githubusercontent.com OIDC provider does not already exist in the AWS account"
}

provider "aws" {
  profile = var.profile
  region  = var.region
}

data "aws_caller_identity" "me" {}

locals {
  name   = "derattler"
  bucket = "derattler-${data.aws_caller_identity.me.account_id}"
}

# ---------- storage ----------
resource "aws_s3_bucket" "b" {
  bucket        = local.bucket
  force_destroy = true
}

resource "aws_s3_bucket_lifecycle_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  dynamic "rule" {
    for_each = toset(["in/", "out/", "raw/"]) # code/ must survive
    content {
      id     = "expire-${trimsuffix(rule.value, "/")}"
      status = "Enabled"
      filter { prefix = rule.value }
      expiration { days = 7 }
      abort_incomplete_multipart_upload { days_after_initiation = 1 }
    }
  }
}

resource "aws_s3_object" "worker_code" { # pulled by spot instances; same zip the Lambda runs
  bucket      = aws_s3_bucket.b.id
  key         = "code/worker.zip"
  source      = "${path.module}/../build/worker.zip"
  source_hash = filemd5("${path.module}/../build/worker.zip") # not etag: multipart uploads never match a plain md5
}

resource "aws_s3_object" "site_index" {
  bucket       = aws_s3_bucket.b.id
  key          = "site/index.html"
  source       = "${path.module}/../site/index.html"
  source_hash  = filemd5("${path.module}/../site/index.html")
  content_type = "text/html; charset=utf-8"
}

resource "aws_s3_object" "site_presets_js" {
  bucket       = aws_s3_bucket.b.id
  key          = "site/presets.js"
  source       = "${path.module}/../site/presets.js"
  source_hash  = filemd5("${path.module}/../site/presets.js")
  content_type = "application/javascript; charset=utf-8"
}

resource "aws_s3_bucket_cors_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  cors_rule {
    allowed_methods = ["POST", "GET"]
    allowed_origins = [
      trimsuffix(aws_lambda_function_url.web.function_url, "/"),
      "https://${aws_cloudfront_distribution.cdn.domain_name}"
    ]
    allowed_headers = ["*"]
    expose_headers  = ["ETag"]
    max_age_seconds = 3600
  }
}

resource "aws_s3_bucket_notification" "b" {
  bucket = aws_s3_bucket.b.id
  lambda_function {
    lambda_function_arn = aws_lambda_function.worker.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "in/"
  }
  depends_on = [aws_lambda_permission.s3]
}

# ---------- iam ----------
data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "web" {
  name               = "${local.name}-web"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role" "worker" {
  name               = "${local.name}-worker"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "web_logs" {
  role       = aws_iam_role.web.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy_attachment" "worker_logs" {
  role       = aws_iam_role.worker.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "web" {
  role = aws_iam_role.web.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.b.arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], Resource = "${aws_s3_bucket.b.arn}/*" },
    ]
  })
}

resource "aws_iam_role_policy" "worker" {
  role = aws_iam_role.worker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.b.arn}/in/*" },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.b.arn}/out/*" },
      { Effect = "Allow", Action = ["ec2:RunInstances", "ec2:CreateTags"], Resource = "*" },
      { Effect = "Allow", Action = ["iam:PassRole"], Resource = aws_iam_role.instance.arn },
      { Effect = "Allow", Action = ["ssm:GetParameters"], Resource = "arn:aws:ssm:${var.region}::parameter/aws/service/ami-amazon-linux-latest/*" },
      { Effect = "Allow", Action = ["sqs:SendMessage", "sqs:GetQueueAttributes"], Resource = aws_sqs_queue.jobs.arn },
      { Effect = "Allow", Action = ["ec2:DescribeInstances"], Resource = "*" },
    ]
  })
}

# ---------- spot instances for long jobs ----------
data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "instance" {
  name               = "${local.name}-instance"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy" "instance" {
  role = aws_iam_role.instance.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.b.arn
      },
      {
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${aws_s3_bucket.b.arn}/in/*",
          "${aws_s3_bucket.b.arn}/code/*",
          "${aws_s3_bucket.b.arn}/test-videos/*"
        ]
      },
      {
        Effect = "Allow"
        Action = ["s3:PutObject"]
        Resource = [
          "${aws_s3_bucket.b.arn}/out/*",
          "${aws_s3_bucket.b.arn}/site/benchmarks/*",
          "${aws_s3_bucket.b.arn}/benchmarks/*"
        ]
      },
      {
        Effect = "Allow"
        Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
        Resource = [
          "${aws_cloudwatch_log_group.instance.arn}:*",
          "${aws_cloudwatch_log_group.benchmark.arn}:*"
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = aws_ssm_parameter.cwagent.arn
      },
      {
        Effect   = "Allow"
        Action   = ["cloudfront:CreateInvalidation"]
        Resource = aws_cloudfront_distribution.cdn.arn
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"]
        Resource = aws_sqs_queue.jobs.arn
      }
    ]
  })
}

# The instance's whole console output (cloud-init runs user-data with output to this file) becomes one log stream.
resource "aws_cloudwatch_log_group" "instance" {
  name              = "/${local.name}/instance"
  retention_in_days = 14
}

resource "aws_ssm_parameter" "cwagent" {
  name = "/${local.name}/cwagent-config"
  type = "String"
  value = jsonencode({
    agent = { run_as_user = "root" } # the log file is root-owned
    logs = {
      force_flush_interval = 5
      logs_collected = { files = { collect_list = [{
        file_path       = "/var/log/cloud-init-output.log"
        log_group_name  = aws_cloudwatch_log_group.instance.name
        log_stream_name = "{instance_id}"
        timezone        = "UTC"
      }] } }
    }
  })
}

resource "aws_iam_instance_profile" "instance" {
  name = "${local.name}-instance"
  role = aws_iam_role.instance.name
}

data "aws_vpc" "default" { default = true }

resource "aws_security_group" "instance" {
  name        = "${local.name}-instance"
  description = "derattler spot worker: no ingress"
  vpc_id      = data.aws_vpc.default.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ---------- sqs job queue ----------
resource "aws_sqs_queue" "jobs" {
  name                       = "${local.name}-jobs"
  visibility_timeout_seconds = 43200  # 12h; daemon extends per-job every 4 min
  message_retention_seconds  = 604800 # 7 days, matches S3 lifecycle
  receive_wait_time_seconds  = 20     # long-poll default
}

# ---------- lambdas ----------
resource "aws_cloudwatch_log_group" "web" {
  name              = "/aws/lambda/${local.name}-web"
  retention_in_days = 14
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${local.name}-worker"
  retention_in_days = 14
}

resource "aws_lambda_function" "web" {
  function_name    = "${local.name}-web"
  role             = aws_iam_role.web.arn
  filename         = "${path.module}/../build/web.zip"
  source_code_hash = filebase64sha256("${path.module}/../build/web.zip")
  handler          = "handler.handler"
  runtime          = "python3.12"
  architectures    = [var.arch]
  memory_size      = 256
  timeout          = 15
  environment {
    variables = { BUCKET = aws_s3_bucket.b.id, APP_TOKEN = var.app_token }
  }
  depends_on = [aws_cloudwatch_log_group.web, aws_iam_role_policy_attachment.web_logs]
}

resource "aws_lambda_function_url" "web" {
  function_name      = aws_lambda_function.web.function_name
  authorization_type = "NONE" # the function checks its own bearer token
}

resource "aws_lambda_permission" "url" {
  statement_id           = "public-url"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.web.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_function" "worker" {
  function_name                  = "${local.name}-worker"
  role                           = aws_iam_role.worker.arn
  filename                       = "${path.module}/../build/worker.zip"
  source_code_hash               = filebase64sha256("${path.module}/../build/worker.zip")
  handler                        = "handler.handler"
  runtime                        = "python3.12"
  architectures                  = [var.arch]
  memory_size                    = 256
  timeout                        = 60
  reserved_concurrent_executions = 2
  environment {
    variables = {
      BUCKET               = aws_s3_bucket.b.id
      INSTANCE_TYPE        = var.instance_type
      INSTANCE_PROFILE_ARN = aws_iam_instance_profile.instance.arn
      SECURITY_GROUP_ID    = aws_security_group.instance.id
      CODE_KEY             = aws_s3_object.worker_code.key
      CW_CONFIG_PARAM      = aws_ssm_parameter.cwagent.name
      LOG_GROUP            = aws_cloudwatch_log_group.instance.name
      QUEUE_URL            = aws_sqs_queue.jobs.url
      MAX_INSTANCES        = tostring(var.max_worker_instances)
    }
  }
  depends_on = [aws_cloudwatch_log_group.worker, aws_iam_role_policy_attachment.worker_logs]
}

resource "aws_lambda_function_event_invoke_config" "worker" {
  function_name          = aws_lambda_function.worker.function_name
  maximum_retry_attempts = 0 # failures are deterministic; the worker reports them itself
}

resource "aws_lambda_permission" "s3" {
  statement_id  = "s3-in-prefix"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.worker.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.b.arn
}

# ---------- spot recovery & queue sweeper ----------
resource "aws_cloudwatch_event_rule" "worker_recovery" {
  name        = "${local.name}-worker-recovery"
  description = "Trigger worker Lambda on EC2 Spot interruption or termination"
  event_pattern = jsonencode({
    source = ["aws.ec2"]
    detail-type = [
      "EC2 Spot Instance Interruption Warning",
      "EC2 Instance State-change Notification"
    ]
  })
}

resource "aws_cloudwatch_event_target" "worker_recovery" {
  rule      = aws_cloudwatch_event_rule.worker_recovery.name
  target_id = "TriggerWorkerLambda"
  arn       = aws_lambda_function.worker.arn
}

resource "aws_lambda_permission" "worker_recovery" {
  statement_id  = "eventbridge-worker-recovery"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.worker.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.worker_recovery.arn
}

resource "aws_cloudwatch_event_rule" "queue_sweeper" {
  name                = "${local.name}-queue-sweeper"
  description         = "Periodic queue check to ensure orphaned jobs scale out workers"
  schedule_expression = "rate(5 minutes)"
}

resource "aws_cloudwatch_event_target" "queue_sweeper" {
  rule      = aws_cloudwatch_event_rule.queue_sweeper.name
  target_id = "TriggerWorkerLambda"
  arn       = aws_lambda_function.worker.arn
}

resource "aws_lambda_permission" "queue_sweeper" {
  statement_id  = "eventbridge-queue-sweeper"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.worker.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.queue_sweeper.arn
}

# ---------- cost guard ----------
resource "aws_budgets_budget" "b" {
  count        = var.budget_email == "" ? 0 : 1
  name         = local.name
  budget_type  = "COST"
  limit_amount = "10"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}

# ---------- cloudfront & edge delivery ----------
resource "aws_cloudfront_origin_access_control" "s3" {
  name                              = "${local.name}-s3-oac"
  description                       = "OAC for derattler S3 static site and benchmark artifacts"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

data "aws_cloudfront_cache_policy" "caching_optimized" {
  name = "Managed-CachingOptimized"
}

data "aws_cloudfront_cache_policy" "caching_disabled" {
  name = "Managed-CachingDisabled"
}

data "aws_cloudfront_origin_request_policy" "all_viewer_except_host_header" {
  name = "Managed-AllViewerExceptHostHeader"
}

resource "aws_cloudfront_distribution" "cdn" {
  enabled             = true
  is_ipv6_enabled     = true
  comment             = "derattler CDN with S3 static hosting and Lambda Function URL API"
  default_root_object = "index.html"
  price_class         = "PriceClass_100"

  origin {
    domain_name              = aws_s3_bucket.b.bucket_regional_domain_name
    origin_id                = "s3-site"
    origin_path              = "/site"
    origin_access_control_id = aws_cloudfront_origin_access_control.s3.id
  }

  origin {
    domain_name              = aws_s3_bucket.b.bucket_regional_domain_name
    origin_id                = "s3-benchmarks"
    origin_access_control_id = aws_cloudfront_origin_access_control.s3.id
  }

  origin {
    domain_name = replace(replace(aws_lambda_function_url.web.function_url, "https://", ""), "/", "")
    origin_id   = "lambda-web-api"

    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }

  default_cache_behavior {
    target_origin_id       = "s3-site"
    allowed_methods        = ["GET", "HEAD", "OPTIONS"]
    cached_methods         = ["GET", "HEAD"]
    viewer_protocol_policy = "redirect-to-https"
    compress               = true
    cache_policy_id        = data.aws_cloudfront_cache_policy.caching_optimized.id
  }

  ordered_cache_behavior {
    path_pattern           = "/benchmarks/*"
    target_origin_id       = "s3-benchmarks"
    allowed_methods        = ["GET", "HEAD", "OPTIONS"]
    cached_methods         = ["GET", "HEAD"]
    viewer_protocol_policy = "redirect-to-https"
    compress               = true
    cache_policy_id        = data.aws_cloudfront_cache_policy.caching_optimized.id
  }

  ordered_cache_behavior {
    path_pattern             = "/jobs*"
    target_origin_id         = "lambda-web-api"
    allowed_methods          = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]
    cached_methods           = ["GET", "HEAD"]
    viewer_protocol_policy   = "redirect-to-https"
    cache_policy_id          = data.aws_cloudfront_cache_policy.caching_disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_viewer_except_host_header.id
  }

  ordered_cache_behavior {
    path_pattern             = "/videos*"
    target_origin_id         = "lambda-web-api"
    allowed_methods          = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]
    cached_methods           = ["GET", "HEAD"]
    viewer_protocol_policy   = "redirect-to-https"
    cache_policy_id          = data.aws_cloudfront_cache_policy.caching_disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_viewer_except_host_header.id
  }

  ordered_cache_behavior {
    path_pattern             = "/presets"
    target_origin_id         = "lambda-web-api"
    allowed_methods          = ["GET", "HEAD", "OPTIONS"]
    cached_methods           = ["GET", "HEAD"]
    viewer_protocol_policy   = "redirect-to-https"
    cache_policy_id          = data.aws_cloudfront_cache_policy.caching_disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_viewer_except_host_header.id
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

resource "aws_s3_bucket_policy" "cdn" {
  bucket = aws_s3_bucket.b.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "AllowCloudFrontServicePrincipalReadOnly"
        Effect = "Allow"
        Principal = {
          Service = "cloudfront.amazonaws.com"
        }
        Action = "s3:GetObject"
        Resource = [
          "${aws_s3_bucket.b.arn}/site/*",
          "${aws_s3_bucket.b.arn}/benchmarks/*"
        ]
        Condition = {
          StringEquals = {
            "AWS:SourceArn" = aws_cloudfront_distribution.cdn.arn
          }
        }
      }
    ]
  })
}

# ---------- benchmark lambda & spot runner ----------
resource "aws_cloudwatch_log_group" "benchmark" {
  name              = "/${local.name}/benchmark"
  retention_in_days = 14
}

resource "aws_iam_role" "benchmark" {
  name               = "${local.name}-benchmark"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "benchmark_logs" {
  role       = aws_iam_role.benchmark.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "benchmark" {
  role = aws_iam_role.benchmark.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ec2:RunInstances", "ec2:CreateTags"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["iam:PassRole"]
        Resource = aws_iam_role.instance.arn
      },
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameters"]
        Resource = "arn:aws:ssm:${var.region}::parameter/aws/service/ami-amazon-linux-latest/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.b.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.b.arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["cloudfront:CreateInvalidation"]
        Resource = aws_cloudfront_distribution.cdn.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
        Resource = "${aws_cloudwatch_log_group.benchmark.arn}:*"
      }
    ]
  })
}

resource "aws_lambda_function" "benchmark" {
  function_name    = "${local.name}-benchmark"
  role             = aws_iam_role.benchmark.arn
  filename         = "${path.module}/../build/benchmark.zip"
  source_code_hash = filebase64sha256("${path.module}/../build/benchmark.zip")
  handler          = "handler.handler"
  runtime          = "python3.12"
  architectures    = [var.arch]
  memory_size      = 256
  timeout          = 60
  environment {
    variables = {
      BUCKET                     = aws_s3_bucket.b.id
      SECURITY_GROUP_ID          = aws_security_group.instance.id
      INSTANCE_PROFILE_ARN       = aws_iam_instance_profile.instance.arn
      CW_CONFIG_PARAM            = aws_ssm_parameter.cwagent.name
      LOG_GROUP                  = aws_cloudwatch_log_group.instance.name
      CLOUDFRONT_DISTRIBUTION_ID = aws_cloudfront_distribution.cdn.id
      CLOUDFRONT_DOMAIN          = aws_cloudfront_distribution.cdn.domain_name
    }
  }
  depends_on = [aws_cloudwatch_log_group.benchmark, aws_iam_role_policy_attachment.benchmark_logs]
}

# ---------- github actions oidc ----------
resource "aws_iam_openid_connect_provider" "github" {
  count           = var.create_github_oidc_provider ? 1 : 0
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = ["6938fd4d98bab03faadb97b34396831e3780aea1", "1c58a3a8518e8759bf075b76b750d4f8d22494da"]
}

locals {
  github_oidc_provider_arn = var.create_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : "arn:aws:iam::${data.aws_caller_identity.me.account_id}:oidc-provider/token.actions.githubusercontent.com"
}

data "aws_iam_policy_document" "github_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.github_oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values = [
        "repo:${var.github_repo}:*",
        "repo:${replace(var.github_repo, "/", "*")}*:*",
        "repo:${var.github_repo}:ref:refs/heads/main"
      ]
    }
  }
}

resource "aws_iam_role" "github_actions" {
  name               = "${local.name}-github-benchmark"
  assume_role_policy = data.aws_iam_policy_document.github_assume.json
}

resource "aws_iam_role_policy" "github_actions" {
  role = aws_iam_role.github_actions.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.benchmark.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:FilterLogEvents", "logs:GetLogEvents", "logs:DescribeLogStreams"]
        Resource = ["${aws_cloudwatch_log_group.benchmark.arn}", "${aws_cloudwatch_log_group.benchmark.arn}:*"]
      },
      {
        Effect   = "Allow"
        Action   = ["cloudfront:GetInvalidation", "cloudfront:CreateInvalidation"]
        Resource = aws_cloudfront_distribution.cdn.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.b.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.b.arn}/*"
      }
    ]
  })
}

# ---------- outputs ----------
output "url" {
  value = "https://${aws_cloudfront_distribution.cdn.domain_name}"
}

output "cloudfront_id" {
  value = aws_cloudfront_distribution.cdn.id
}

output "bucket" {
  value = aws_s3_bucket.b.id
}

output "web_lambda_url" {
  value = aws_lambda_function_url.web.function_url
}

output "benchmark_lambda" {
  value = aws_lambda_function.benchmark.function_name
}

output "github_actions_role_arn" {
  value = aws_iam_role.github_actions.arn
}

output "logs_command" { # used by `make logs`
  value = "aws --profile ${var.profile} --region ${var.region} logs tail"
}

output "log_groups" { # spot instances first, then the lambdas
  value = [
    aws_cloudwatch_log_group.instance.name,
    aws_cloudwatch_log_group.benchmark.name,
    aws_cloudwatch_log_group.worker.name,
    aws_cloudwatch_log_group.web.name
  ]
}

output "queue_url" {
  value = aws_sqs_queue.jobs.url
}
