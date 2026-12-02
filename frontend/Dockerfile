FROM node:24-slim

WORKDIR /srv/frontend
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
ARG API_INTERNAL_URL=http://api:8000
# Public settings are written into the pages at build time, so they are build arguments.
ARG NEXT_PUBLIC_CONTACT_EMAIL=
ARG NEXT_PUBLIC_REPOSITORY_URL=
ENV API_INTERNAL_URL=$API_INTERNAL_URL NEXT_TELEMETRY_DISABLED=1 \
    NEXT_PUBLIC_CONTACT_EMAIL=$NEXT_PUBLIC_CONTACT_EMAIL NEXT_PUBLIC_REPOSITORY_URL=$NEXT_PUBLIC_REPOSITORY_URL
RUN npm run build
RUN chown -R node /srv/frontend
USER node
EXPOSE 3000
CMD ["npm", "start"]
