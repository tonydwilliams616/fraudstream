# -----------------------------------------------------------------------------
# 05-registry/replication.tf - copies every image to the DR region (Phase 7).
#
# What: a registry-level replication rule (every push to <project>/* in
#       us-east-1 is copied to us-west-2) and, in us-west-2, a repository
#       creation template so the repositories ECR creates for the copies get
#       the same settings as ours: immutable tags, AES256 encryption and the
#       "keep 5 images" lifecycle policy.
# Why:  a restore in us-west-2 has to pull images from us-west-2 - an ECR
#       registry is regional. Replication keeps the image DIGEST identical, so
#       "pinned by digest" means the same image in both regions.
# Not copied: images pushed before this rule existed. The next image build
#       pushes fresh ones; run it once after the apply.
# Stack type: PERSISTENT. Cost: $0.10/GB-month for the copies (~5 images per
#       repository) + $0.02/GB per push copied - cents a month.
# -----------------------------------------------------------------------------
resource "aws_ecr_replication_configuration" "this" {
  replication_configuration {
    rule {
      destination {
        region      = var.dr_region
        registry_id = var.aws_account_id
      }

      repository_filter {
        filter      = "${var.project_name}/"
        filter_type = "PREFIX_MATCH"
      }
    }
  }
}

# Repositories created in the DR region by replication take these settings
# (without a template they'd be mutable with no lifecycle policy, and old
# images would pile up there forever).
resource "aws_ecr_repository_creation_template" "replicas" {
  provider = aws.dr

  prefix      = var.project_name
  description = "Settings for ${var.project_name}/* repositories created by replication from ${var.aws_region}"
  applied_for = ["REPLICATION"]

  image_tag_mutability = "IMMUTABLE"
  lifecycle_policy     = local.lifecycle_policy

  encryption_configuration {
    encryption_type = "AES256"
  }
}
