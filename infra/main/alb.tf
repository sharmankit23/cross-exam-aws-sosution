# The load balancer: the one way in. HTTP on port 80, from allowed_cidr only (network.tf), to the web container,
# which forwards /api/* to the API on localhost (app/ui/server.py).
#
# HTTP, not HTTPS: HTTPS needs a domain name and a certificate (ACM). With traffic from one IP, that is
# acceptable for a learning deploy; real users need both, and a login instead of the X-User header.

resource "aws_lb" "main" {
  name               = local.name
  load_balancer_type = "application"
  internal           = false
  security_groups    = [aws_security_group.alb.id]
  subnets            = local.alb_subnets
  idle_timeout       = 120 # an upload of a big batch may take a while
}

resource "aws_lb_target_group" "web" {
  name                 = "${local.name}-web"
  port                 = 8080
  protocol             = "HTTP"
  target_type          = "ip" # Fargate tasks are reached by their own IP (awsvpc)
  vpc_id               = data.aws_vpc.default.id
  deregistration_delay = 30 # finish open requests for 30 s when a task is replaced (default 300)

  health_check {
    # Through the screen server to the API and on to the database: green means the whole path works.
    path                = "/api/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web.arn
  }
}
