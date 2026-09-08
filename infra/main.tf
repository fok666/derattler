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
variable "instance_type" { default = "c7a.large" } # long jobs: fastest single thread per $; spot ~ $0.047/h in eu-west-1
variable "arch" { default = "x86_64" }             # measured 193 s vs 331 s on arm64 for the same clip; vidstab is single-threaded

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
    for_each = toset(["in/", "long/", "out/"]) # code/ must survive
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

resource "aws_s3_bucket_cors_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  cors_rule {
    allowed_methods = ["POST", "GET"]
    allowed_origins = [trimsuffix(aws_lambda_function_url.web.function_url, "/")]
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
  lambda_function {
    lambda_function_arn = aws_lambda_function.worker.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "long/"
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
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${aws_s3_bucket.b.arn}/long/*", "${aws_s3_bucket.b.arn}/code/*"] },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.b.arn}/out/*" },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"], Resource = "${aws_cloudwatch_log_group.instance.arn}:*" },
      { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = aws_ssm_parameter.cwagent.arn },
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
  memory_size                    = 10240 # 6 vCPU; ffmpeg scales with it
  timeout                        = 900   # ponytail: 15 min ceiling per clip, Fargate Spot when it bites
  reserved_concurrent_executions = 2
  ephemeral_storage { size = 10240 }
  environment {
    variables = {
      INSTANCE_TYPE        = var.instance_type
      INSTANCE_PROFILE_ARN = aws_iam_instance_profile.instance.arn
      SECURITY_GROUP_ID    = aws_security_group.instance.id
      CODE_KEY             = aws_s3_object.worker_code.key
      CW_CONFIG_PARAM      = aws_ssm_parameter.cwagent.name
      LOG_GROUP            = aws_cloudwatch_log_group.instance.name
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

output "url" {
  value = aws_lambda_function_url.web.function_url
}

output "logs_command" { # used by `make logs`
  value = "aws --profile ${var.profile} --region ${var.region} logs tail"
}

output "log_groups" { # spot instances first, then the two lambdas
  value = [aws_cloudwatch_log_group.instance.name, aws_cloudwatch_log_group.worker.name, aws_cloudwatch_log_group.web.name]
}
